"""Mission Edit + deletion lifecycle (owner policy) and F2 channel ownership.

What this pins down, against the real engine and the real route functions:

  field policy
    * name/description are editable at any time, with or without activity
    * target/reward_* are editable ONLY while the mission has no progress,
      no completions and no parked reward — enforced inside the same
      BEGIN IMMEDIATE transaction as the UPDATE, so a progress write cannot
      land between the check and the write
    * type/period/channel_id are never editable, and `enabled` is not
      accepted on the edit route (it belongs to .../toggle)
    * unknown fields, non-scalar values and a body naming `guild_id`/`id`
      are refused rather than silently ignored

  historical safety
    * an edit never touches mission_progress, never touches a pending_rewards
      row (payload included) and never re-prices a completion: the log joins
      the CURRENT definition, so a name edit changes only the displayed name,
      and the fields it *would* re-price are locked once activity exists
    * a disabled mission keeps its progress and its pending rewards

  deletion
    * hard delete only with no progress, no completions, no parked reward
    * otherwise a conflict response (409 / engine code "has_activity"),
      nothing deleted, no orphan progress rows left behind

  F2 channel ownership
    * the create route only accepts a channel that exists in the SESSION
      guild's own channel list and whose type the mission can count in;
      a channel from another guild cannot match, because the list is fetched
      for the session guild with the bot token
    * an unverifiable channel (Discord unreachable) fails closed: 400 and
      nothing written

  isolation / auth
    * 401 without a session, 403 below admin, 404 for another guild's id

Scratch DB only (DATABASE_PATH below). CSRF is enforced for unsafe methods
by dashboard/api/__init__.py's shared before_request hook, which these
direct route calls deliberately bypass so the permission/guild/field checks
can be tested in isolation.

    python -m pytest tests/test_mission_edit_lifecycle.py
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("OWNER_ID", "704453350384730237")
os.environ.setdefault(
    "DATABASE_PATH",
    os.path.join(tempfile.gettempdir(), "nilive-mission-edit-lifecycle.db")
)

import aiosqlite  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402

import discord  # noqa: E402
from flask import Flask, session as flask_session  # noqa: E402

import database  # noqa: E402
from cogs import missions as cog_missions  # noqa: E402
from utils import mission_engine as me  # noqa: E402
from dashboard import auth as dash_auth  # noqa: E402
from dashboard import permissions as dash_perms  # noqa: E402
from dashboard.api import missions as api_missions  # noqa: E402
from dashboard.utils import channel_validation  # noqa: E402

GUILD_A, GUILD_B = 881001, 881002
ADMIN_ID = 881500
MEMBER = 881600
_db_ready = False


# ═══════════════════════════════════════════════════════════════════════
# Fixtures
# ═══════════════════════════════════════════════════════════════════════
@pytest_asyncio.fixture(autouse=True)
async def scratch_db():
    global _db_ready
    if not _db_ready:
        await database.init_db()
        await me.ensure_tables()
        _db_ready = True
    async with aiosqlite.connect(me.DB_PATH) as db:
        await db.execute("DELETE FROM missions_definitions WHERE guild_id IN (?, ?)",
                         (GUILD_A, GUILD_B))
        await db.execute("DELETE FROM mission_progress WHERE guild_id IN (?, ?)",
                         (GUILD_A, GUILD_B))
        await db.execute("DELETE FROM pending_rewards WHERE guild_id IN (?, ?)",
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
    """Control what the permission decorator sees, and mute the audit log."""
    def _grant(*, level="admin", authenticated=True):
        monkeypatch.setattr(dash_auth, "is_session_valid", lambda: authenticated)
        monkeypatch.setattr(dash_auth, "refresh_session_if_needed", lambda: None)

        async def _level(guild_id, user_id):
            return level

        monkeypatch.setattr(dash_perms, "_get_permission_level", _level)

    monkeypatch.setattr(api_missions, "log_action", lambda *a, **k: None)
    return _grant


def _call(app, fn, *args, method="POST", guild=GUILD_A, body=None, query=""):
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


# ═══════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════
async def _definition(guild_id=GUILD_A, **kwargs):
    payload = dict(name="Mission", mtype="messages", target=5,
                   reward_type="coins", reward_value="100", period="daily")
    payload.update(kwargs)
    return await me.create_definition(guild_id, **payload)


async def _row(mission_id):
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


async def _add_progress(mission_id, guild_id=GUILD_A, user_id=MEMBER,
                        progress=1, completed=0):
    async with aiosqlite.connect(me.DB_PATH) as db:
        await db.execute(
            "INSERT INTO mission_progress "
            "(guild_id, user_id, mission_id, period_key, progress, completed, "
            " completed_at) VALUES (?, ?, ?, '2099-01-01', ?, ?, ?)",
            (guild_id, user_id, mission_id, progress, completed,
             "2099-01-01T00:00:00+00:00" if completed else None))
        await db.commit()


async def _add_pending_reward(mission_id, guild_id=GUILD_A, user_id=MEMBER,
                              amount="100"):
    """A parked reward in exactly the shape record_activities() writes."""
    payload = {
        "amount": amount, "role_id": None, "item_name": None,
        "duration_hours": None, "reason": "Mission complete: Mission",
        "source": "mission",
        "idempotency_key": f"mission:{guild_id}:{user_id}:{mission_id}:2099-01-01",
    }
    async with aiosqlite.connect(me.DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO pending_rewards "
            "(guild_id, user_id, reward_type, payload, source, reason, status, "
            " attempts, created_at, updated_at) "
            "VALUES (?, ?, 'coins', ?, 'mission', 'Mission complete', "
            "        'pending', 0, '2099-01-01T00:00:00+00:00', "
            "        '2099-01-01T00:00:00+00:00')",
            (guild_id, user_id, json.dumps(payload)))
        await db.commit()
        return cur.lastrowid


async def _progress_rows(mission_id):
    async with aiosqlite.connect(me.DB_PATH) as db:
        cur = await db.execute(
            "SELECT user_id, period_key, progress, completed, completed_at "
            "FROM mission_progress WHERE mission_id=? ORDER BY user_id",
            (mission_id,))
        return await cur.fetchall()


async def _pending_rows(guild_id=GUILD_A):
    async with aiosqlite.connect(me.DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, user_id, reward_type, payload, status, attempts "
            "FROM pending_rewards WHERE guild_id=? ORDER BY id", (guild_id,))
        return await cur.fetchall()


async def _orphan_progress_count(guild_id=GUILD_A):
    """mission_progress rows whose definition no longer exists."""
    async with aiosqlite.connect(me.DB_PATH) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM mission_progress mp WHERE mp.guild_id=? AND "
            "NOT EXISTS (SELECT 1 FROM missions_definitions md "
            "            WHERE md.id = mp.mission_id)", (guild_id,))
        return (await cur.fetchone())[0]


# ═══════════════════════════════════════════════════════════════════════
# 1. Field policy — engine
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_metadata_edit_allowed_on_a_mission_with_activity():
    mission_id = await _definition()
    await _add_progress(mission_id, progress=3)
    await _add_pending_reward(mission_id)

    result = await me.update_definition(
        GUILD_A, mission_id, {"name": "Renamed", "description": "Better text"})

    assert result["ok"] is True
    row = await _row(mission_id)
    assert row["name"] == "Renamed"
    assert row["description"] == "Better text"
    # Nothing historical moved.
    assert await _progress_rows(mission_id) == [
        (MEMBER, "2099-01-01", 3, 0, None)]
    assert len(await _pending_rows()) == 1


@pytest.mark.asyncio
async def test_sensitive_edit_allowed_while_mission_has_no_activity():
    mission_id = await _definition(target=5, reward_value="100")

    result = await me.update_definition(
        GUILD_A, mission_id,
        {"target": 12, "reward_type": "xp", "reward_value": "250",
         "reward_duration_hours": None})

    assert result["ok"] is True
    row = await _row(mission_id)
    assert row["target"] == 12
    assert row["reward_type"] == "xp"
    assert row["reward_value"] == "250"


@pytest.mark.asyncio
async def test_sensitive_edit_refused_once_any_progress_row_exists():
    mission_id = await _definition(target=5)
    await _add_progress(mission_id, progress=0)   # touched but not advanced

    result = await me.update_definition(GUILD_A, mission_id, {"target": 1})

    assert result["ok"] is False
    assert result["code"] == "has_activity"
    assert result["activity"]["progress_rows"] == 1
    assert (await _row(mission_id))["target"] == 5


@pytest.mark.asyncio
async def test_sensitive_edit_refused_once_a_completion_exists():
    mission_id = await _definition(target=5)
    await _add_progress(mission_id, progress=5, completed=1)

    result = await me.update_definition(
        GUILD_A, mission_id, {"reward_value": "99999"})

    assert result["ok"] is False
    assert result["code"] == "has_activity"
    assert result["activity"]["completed"] == 1
    assert (await _row(mission_id))["reward_value"] == "100"


@pytest.mark.asyncio
async def test_sensitive_edit_refused_while_a_reward_is_parked():
    mission_id = await _definition()
    await _add_pending_reward(mission_id, amount="100")

    result = await me.update_definition(GUILD_A, mission_id, {"target": 2})

    assert result["ok"] is False
    assert result["code"] == "has_activity"
    assert result["activity"]["pending_rewards"] == 1
    # The parked amount is untouched — an edit can never rewrite a debt.
    assert json.loads((await _pending_rows())[0][3])["amount"] == "100"


@pytest.mark.asyncio
async def test_metadata_edit_still_works_when_sensitive_fields_are_locked():
    mission_id = await _definition()
    await _add_progress(mission_id)

    assert (await me.update_definition(
        GUILD_A, mission_id, {"name": "Still editable"}))["ok"] is True
    assert (await _row(mission_id))["name"] == "Still editable"


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"type": "words"},                       # Immutable: reinterprets progress
    {"period": "weekly"},                    # Immutable: reinterprets periods
    {"channel_id": "123456789012345678"},    # Immutable: redirects counting
    {"enabled": True},                       # Toggle route owns this
    {"id": 5},
    {"guild_id": GUILD_B},
    {"name": "ok", "unknown_field": 1},
    {},                                      # Nothing to do
])
async def test_edit_rejects_every_field_outside_the_allowlist(changes):
    mission_id = await _definition()

    with pytest.raises(ValueError):
        await me.update_definition(GUILD_A, mission_id, changes)

    row = await _row(mission_id)
    assert (row["name"], row["type"], row["period"], row["target"]) == \
        ("Mission", "messages", "daily", 5)
    assert row["enabled"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"target": 0},
    {"target": "many"},
    {"reward_type": "gold"},
    {"reward_value": ""},
    {"reward_duration_hours": 0},
    {"reward_duration_hours": "soon"},
    {"name": "   "},
    {"name": "x" * (me.MAX_NAME_LENGTH + 1)},
    {"description": "x" * (me.MAX_DESCRIPTION_LENGTH + 1)},
])
async def test_edit_rejects_malformed_values_without_writing(changes):
    mission_id = await _definition()

    with pytest.raises(ValueError):
        await me.update_definition(GUILD_A, mission_id, changes)

    row = await _row(mission_id)
    assert row["name"] == "Mission"
    assert row["target"] == 5
    assert row["reward_type"] == "coins"


@pytest.mark.asyncio
async def test_edit_cannot_cross_a_guild_boundary():
    foreign = await _definition(GUILD_B, name="Foreign")

    result = await me.update_definition(GUILD_A, foreign, {"name": "Stolen"})

    assert result == {"ok": False, "code": "not_found"}
    assert (await _row(foreign))["name"] == "Foreign"


@pytest.mark.asyncio
async def test_get_definition_is_guild_scoped():
    foreign = await _definition(GUILD_B, name="Foreign")

    assert await me.get_definition(GUILD_A, foreign) is None
    assert (await me.get_definition(GUILD_B, foreign))["name"] == "Foreign"


# ═══════════════════════════════════════════════════════════════════════
# 2. Concurrency and rollback
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_edit_waits_for_and_then_sees_a_concurrent_progress_write():
    """A progress write that commits while the edit is waiting must lock the
    sensitive fields — proof the check runs inside the write transaction and
    not before it."""
    mission_id = await _definition(target=5)

    async with aiosqlite.connect(me.DB_PATH) as writer:
        await writer.execute("BEGIN IMMEDIATE")
        await writer.execute(
            "INSERT INTO mission_progress "
            "(guild_id, user_id, mission_id, period_key, progress, completed) "
            "VALUES (?, ?, ?, '2099-01-01', 4, 0)",
            (GUILD_A, MEMBER, mission_id))

        edit = asyncio.create_task(
            me.update_definition(GUILD_A, mission_id, {"target": 1}))
        await asyncio.sleep(0.2)
        assert not edit.done(), (
            "the edit must block behind the open progress transaction")

        await writer.commit()
        result = await asyncio.wait_for(edit, timeout=10)

    assert result["ok"] is False
    assert result["code"] == "has_activity"
    assert result["activity"]["progress_rows"] == 1
    assert (await _row(mission_id))["target"] == 5


@pytest.mark.asyncio
async def test_concurrent_edit_and_activity_never_leave_a_partial_edit():
    """Either the edit wins (new target, then the activity counts against it)
    or the activity wins (edit refused, old target). Never both."""
    mission_id = await _definition(target=50)

    result, _ = await asyncio.gather(
        me.update_definition(GUILD_A, mission_id, {"target": 100}),
        me.record_activity(None, GUILD_A, MEMBER, "messages", 1),
    )

    row = await _row(mission_id)
    rows = await _progress_rows(mission_id)
    assert len(rows) == 1, "exactly one progress row, no duplicate counting"
    assert rows[0][2] == 1, "the activity is recorded exactly once"
    if result["ok"]:
        assert row["target"] == 100
    else:
        assert result["code"] == "has_activity"
        assert row["target"] == 50


@pytest.mark.asyncio
async def test_failed_edit_rolls_back_and_leaves_the_db_writable(monkeypatch):
    mission_id = await _definition(target=5)

    async def _boom(*args, **kwargs):
        raise RuntimeError("simulated failure after the activity check")

    monkeypatch.setattr(me, "ensure_item_reward_name", _boom)
    with pytest.raises(RuntimeError):
        await me.update_definition(
            GUILD_A, mission_id,
            {"name": "Renamed", "reward_type": "item", "reward_value": "Potion"})

    row = await _row(mission_id)
    assert row["name"] == "Mission", "the name from the same edit rolled back"
    assert row["reward_type"] == "coins"

    # The transaction was closed, not left open: the next edit goes through.
    monkeypatch.undo()
    assert (await me.update_definition(
        GUILD_A, mission_id, {"name": "Renamed"}))["ok"] is True


# ═══════════════════════════════════════════════════════════════════════
# 3. Historical safety
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_name_edit_changes_display_only_in_the_completion_log():
    mission_id = await _definition(target=5)
    await _add_progress(mission_id, progress=5, completed=1)

    before = await me.get_recent_completions(GUILD_A)
    assert (await me.update_definition(
        GUILD_A, mission_id, {"name": "New name"}))["ok"] is True
    after = await me.get_recent_completions(GUILD_A)

    # Display follows the current definition; nothing stored was rewritten.
    assert before[0]["mission_name"] == "Mission"
    assert after[0]["mission_name"] == "New name"
    for field in ("user_id", "period_key", "completed_at", "mission_id",
                  "type", "target", "reward_type", "reward_value"):
        assert before[0][field] == after[0][field], field
    assert await _progress_rows(mission_id) == [
        (MEMBER, "2099-01-01", 5, 1, "2099-01-01T00:00:00+00:00")]


@pytest.mark.asyncio
async def test_reward_and_target_stay_identical_in_the_log_after_edit_attempts():
    mission_id = await _definition(target=5, reward_value="100")
    await _add_progress(mission_id, progress=5, completed=1)
    log_before = await me.get_recent_completions(GUILD_A)

    for changes in ({"reward_value": "1"}, {"target": 1},
                    {"reward_type": "diamonds"}):
        assert (await me.update_definition(
            GUILD_A, mission_id, changes))["code"] == "has_activity"

    assert await me.get_recent_completions(GUILD_A) == log_before


@pytest.mark.asyncio
async def test_disable_keeps_progress_and_parked_rewards():
    mission_id = await _definition(target=5)
    await _add_progress(mission_id, progress=2)
    await _add_pending_reward(mission_id)
    progress_before = await _progress_rows(mission_id)
    pending_before = await _pending_rows()

    assert await me.set_definition_enabled(GUILD_A, mission_id, False) is True

    row = await _row(mission_id)
    assert row["enabled"] == 0
    assert await _progress_rows(mission_id) == progress_before
    assert await _pending_rows() == pending_before
    # And a disabled mission is skipped by the live definitions query.
    live = await me.get_definitions(GUILD_A, enabled_only=True)
    assert mission_id not in [d["id"] for d in live]


# ═══════════════════════════════════════════════════════════════════════
# 4. Deletion policy
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_delete_allowed_when_the_mission_has_no_history():
    mission_id = await _definition()

    assert await me.delete_definition_checked(GUILD_A, mission_id) == {"ok": True}
    assert await _row(mission_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", ["progress", "completion", "pending"])
async def test_delete_refused_while_history_would_be_orphaned(seed):
    mission_id = await _definition(target=5)
    if seed == "progress":
        await _add_progress(mission_id, progress=2)
    elif seed == "completion":
        await _add_progress(mission_id, progress=5, completed=1)
    else:
        await _add_pending_reward(mission_id)

    result = await me.delete_definition_checked(GUILD_A, mission_id)

    assert result["ok"] is False
    assert result["code"] == "has_activity"
    assert result["activity"]["has_activity"] is True
    assert await _row(mission_id) is not None
    assert await _orphan_progress_count() == 0


@pytest.mark.asyncio
async def test_delete_never_leaves_orphan_progress_rows():
    doomed = await _definition(name="Doomed")
    kept = await _definition(name="Kept")
    await _add_progress(kept, progress=1)

    assert (await me.delete_definition_checked(GUILD_A, doomed))["ok"] is True
    assert (await me.delete_definition_checked(GUILD_A, kept))["code"] == "has_activity"

    assert await _orphan_progress_count() == 0
    assert await _progress_rows(kept) != []


@pytest.mark.asyncio
async def test_delete_cannot_cross_a_guild_boundary():
    foreign = await _definition(GUILD_B, name="Foreign")

    assert await me.delete_definition_checked(GUILD_A, foreign) == {
        "ok": False, "code": "not_found"}
    assert await _row(foreign) is not None


# ═══════════════════════════════════════════════════════════════════════
# 5. API: authentication, authorization, isolation
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_edit_requires_a_session(app, grant):
    grant(authenticated=False)
    mission_id = await _definition()

    response, status = _call(app, api_missions.update_mission_definition_api,
                             mission_id, body={"name": "Hacked"})

    assert status == 401
    assert response.get_json()["success"] is False
    assert (await _row(mission_id))["name"] == "Mission"


@pytest.mark.asyncio
async def test_edit_requires_admin(app, grant):
    grant(level="moderator")
    mission_id = await _definition()

    response, status = _call(app, api_missions.update_mission_definition_api,
                             mission_id, body={"name": "Hacked"})

    assert status == 403
    assert (await _row(mission_id))["name"] == "Mission"


@pytest.mark.asyncio
async def test_edit_cannot_touch_another_guilds_mission(app, grant):
    grant()
    foreign = await _definition(GUILD_B, name="Foreign")

    response, status = _call(app, api_missions.update_mission_definition_api,
                             foreign, body={"name": "Stolen"}, guild=GUILD_A)

    assert status == 404
    assert response.get_json()["success"] is False
    assert (await _row(foreign))["name"] == "Foreign"


@pytest.mark.asyncio
async def test_edit_unknown_id_is_404_not_500(app, grant):
    grant()
    response, status = _call(app, api_missions.update_mission_definition_api,
                             987654321, body={"name": "Ghost"})
    assert status == 404
    assert response.get_json()["success"] is False


@pytest.mark.asyncio
async def test_delete_unknown_id_is_404(app, grant):
    grant()
    response, status = _call(app, api_missions.delete_mission_definition_api,
                             987654321, method="DELETE")
    assert status == 404
    assert response.get_json()["success"] is False


# ═══════════════════════════════════════════════════════════════════════
# 6. API: field allowlist and refusals
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"enabled": False},                      # toggle route owns this
    {"type": "words"},
    {"period": "weekly"},
    {"channel_id": "123456789012345678"},
    {"guild_id": GUILD_B},                   # never from the body
    {"id": 1},
    {"name": "ok", "reward_x": 1},
    {},                                      # nothing to update
    {"name": {"nested": "object"}},          # non-scalar value
    {"target": [5]},
])
async def test_edit_route_refuses_fields_outside_the_allowlist(app, grant, body):
    grant()
    mission_id = await _definition()

    response, status = _call(app, api_missions.update_mission_definition_api,
                             mission_id, body=body)

    assert status == 400, response.get_json()
    assert response.get_json()["success"] is False
    row = await _row(mission_id)
    assert (row["name"], row["type"], row["period"], row["enabled"]) == \
        ("Mission", "messages", "daily", 1)


@pytest.mark.asyncio
async def test_edit_route_400_on_malformed_value_writes_nothing(app, grant):
    grant()
    mission_id = await _definition(target=5)

    response, status = _call(app, api_missions.update_mission_definition_api,
                             mission_id, body={"target": 0})

    assert status == 400
    assert "target" in response.get_json()["error"]
    assert (await _row(mission_id))["target"] == 5


@pytest.mark.asyncio
async def test_edit_route_409_explains_the_lock_and_changes_nothing(app, grant):
    grant()
    mission_id = await _definition(target=5, reward_value="100")
    await _add_progress(mission_id, progress=5, completed=1)
    await _add_pending_reward(mission_id)

    response, status = _call(app, api_missions.update_mission_definition_api,
                             mission_id, body={"reward_value": "1"})

    body = response.get_json()
    assert status == 409
    assert body["success"] is False
    assert body["code"] == "has_activity"
    assert body["activity"]["completed"] == 1
    assert body["activity"]["pending_rewards"] == 1
    assert "disable" in body["error"].lower()
    row = await _row(mission_id)
    assert row["reward_value"] == "100"


@pytest.mark.asyncio
async def test_edit_route_allows_a_name_change_on_a_locked_mission(app, grant):
    grant()
    mission_id = await _definition()
    await _add_progress(mission_id)

    response, status = _call(app, api_missions.update_mission_definition_api,
                             mission_id,
                             body={"name": "Fresh name", "description": "hi"})

    body = response.get_json()
    assert status == 200, body
    assert body["success"] is True
    assert body["changed"] == ["description", "name"]
    assert body["mission"]["name"] == "Fresh name"
    assert (await _row(mission_id))["name"] == "Fresh name"


@pytest.mark.asyncio
async def test_edit_route_is_idempotent_and_never_double_writes(app, grant):
    grant()
    mission_id = await _definition()

    first, first_status = _call(
        app, api_missions.update_mission_definition_api, mission_id,
        body={"name": "Once"})
    second, second_status = _call(
        app, api_missions.update_mission_definition_api, mission_id,
        body={"name": "Once"})

    assert (first_status, second_status) == (200, 200)
    assert first.get_json()["success"] is True
    assert second.get_json()["success"] is True
    assert await _definition_count(GUILD_A) == 1
    assert (await _row(mission_id))["name"] == "Once"


@pytest.mark.asyncio
async def test_delete_route_409_when_history_exists(app, grant):
    grant()
    mission_id = await _definition()
    await _add_progress(mission_id, progress=1)

    response, status = _call(app, api_missions.delete_mission_definition_api,
                             mission_id, method="DELETE")

    body = response.get_json()
    assert status == 409
    assert body["code"] == "has_activity"
    assert "disable" in body["error"].lower()
    assert await _row(mission_id) is not None
    assert await _orphan_progress_count() == 0


@pytest.mark.asyncio
async def test_delete_route_twice_is_404_the_second_time(app, grant):
    grant()
    mission_id = await _definition()

    _first, first_status = _call(
        app, api_missions.delete_mission_definition_api, mission_id,
        method="DELETE")
    _second, second_status = _call(
        app, api_missions.delete_mission_definition_api, mission_id,
        method="DELETE")

    assert (first_status, second_status) == (200, 404)


@pytest.mark.asyncio
async def test_list_exposes_activity_and_the_editable_fields(app, grant):
    grant()
    locked = await _definition(name="Locked")
    open_ = await _definition(name="Open")
    await _add_progress(locked)

    response, status = _call(app, api_missions.get_missions_list_api,
                             method="GET")

    assert status == 200
    rows = {m["id"]: m for m in response.get_json()["missions"]}
    assert rows[locked]["activity"]["has_activity"] is True
    assert rows[locked]["activity"]["progress_rows"] == 1
    assert rows[locked]["editable_fields"] == ["name", "description"]
    assert rows[open_]["activity"]["has_activity"] is False
    assert "target" in rows[open_]["editable_fields"]


@pytest.mark.asyncio
async def test_edit_route_validates_a_role_reward_against_discord(app, grant,
                                                                 monkeypatch):
    grant()
    mission_id = await _definition()

    calls = []

    def _deny(guild_id, role_id, *args, **kwargs):
        calls.append((guild_id, str(role_id)))
        return False, "Nero's highest role must be above @Admin"

    from dashboard.utils import role_validation
    monkeypatch.setattr(role_validation, "validate_assignable_role", _deny)

    response, status = _call(
        app, api_missions.update_mission_definition_api, mission_id,
        body={"reward_type": "role", "reward_value": "970000000000000004"})

    assert status == 400
    assert "above" in response.get_json()["error"]
    assert calls == [(GUILD_A, "970000000000000004")]
    assert (await _row(mission_id))["reward_type"] == "coins"


# ═══════════════════════════════════════════════════════════════════════
# 7. F2 — channel ownership on create
# ═══════════════════════════════════════════════════════════════════════
def _channel(channel_id, name="general", type_=0, guild=GUILD_A):
    return {"id": str(channel_id), "name": name, "type": type_}


def _serve_channels(monkeypatch, channels, error=None):
    calls = []

    def _fetch(guild_id):
        calls.append(guild_id)
        return channels, error

    monkeypatch.setattr(channel_validation, "fetch_guild_channels", _fetch)
    return calls


def _create_body(**overrides):
    body = {"name": "Chan", "type": "messages", "target": 3,
            "period": "daily", "reward_type": "coins", "reward_value": "50"}
    body.update(overrides)
    return body


@pytest.mark.asyncio
async def test_create_accepts_a_channel_of_this_guild(app, grant, monkeypatch):
    grant()
    snowflake = "138001380001380001"          # > 2^53: exact string round-trip
    calls = _serve_channels(monkeypatch, [_channel(snowflake)])

    response, status = _call(app, api_missions.add_mission_definition_api,
                             body=_create_body(channel_id=snowflake))

    assert status == 200, response.get_json()
    assert calls == [GUILD_A], "the session guild is what gets looked up"
    async with aiosqlite.connect(me.DB_PATH) as db:
        cur = await db.execute(
            "SELECT channel_id FROM missions_definitions WHERE guild_id=? "
            "AND name='Chan'", (GUILD_A,))
        assert (await cur.fetchone())[0] == int(snowflake)


@pytest.mark.asyncio
async def test_create_rejects_a_channel_that_is_not_in_this_guild(app, grant,
                                                                 monkeypatch):
    grant()
    _serve_channels(monkeypatch, [_channel("138001380001380009")])

    response, status = _call(app, api_missions.add_mission_definition_api,
                             body=_create_body(channel_id="138001380001380001"))

    assert status == 400
    assert "not found in this server" in response.get_json()["error"]
    assert await _definition_count(GUILD_A) == 0


@pytest.mark.asyncio
async def test_create_rejects_a_channel_of_the_wrong_type(app, grant, monkeypatch):
    grant()
    _serve_channels(monkeypatch, [_channel("138001380001380001", "Voice",
                                           type_=2)])

    response, status = _call(app, api_missions.add_mission_definition_api,
                             body=_create_body(channel_id="138001380001380001"))

    assert status == 400
    assert "text" in response.get_json()["error"].lower()
    assert await _definition_count(GUILD_A) == 0


@pytest.mark.asyncio
async def test_create_rejects_a_category(app, grant, monkeypatch):
    grant()
    _serve_channels(monkeypatch, [_channel("138001380001380001", "Cat", type_=4)])

    response, status = _call(app, api_missions.add_mission_definition_api,
                             body=_create_body(channel_id="138001380001380001"))

    assert status == 400
    assert "category" in response.get_json()["error"].lower()


@pytest.mark.asyncio
async def test_create_accepts_a_voice_channel_for_a_voice_mission(app, grant,
                                                                  monkeypatch):
    grant()
    _serve_channels(monkeypatch, [_channel("138001380001380001", "Voice",
                                           type_=2)])

    response, status = _call(
        app, api_missions.add_mission_definition_api,
        body=_create_body(type="voice_minutes", channel_id="138001380001380001"))

    assert status == 200, response.get_json()


@pytest.mark.asyncio
async def test_create_fails_closed_when_discord_cannot_be_reached(app, grant,
                                                                  monkeypatch):
    grant()
    _serve_channels(monkeypatch, None, error="Network error (ConnectionError)")

    response, status = _call(app, api_missions.add_mission_definition_api,
                             body=_create_body(channel_id="138001380001380001"))

    assert status == 400
    assert "Unable to verify" in response.get_json()["error"]
    assert await _definition_count(GUILD_A) == 0


@pytest.mark.asyncio
async def test_create_rejects_a_malformed_channel_id_without_a_lookup(
        app, grant, monkeypatch):
    grant()
    calls = _serve_channels(monkeypatch, [])

    response, status = _call(app, api_missions.add_mission_definition_api,
                             body=_create_body(channel_id="everywhere"))

    assert status == 400
    assert "valid channel ID" in response.get_json()["error"]
    assert calls == []


@pytest.mark.asyncio
async def test_create_without_a_channel_does_no_discord_lookup(app, grant,
                                                               monkeypatch):
    grant()
    calls = _serve_channels(monkeypatch, [], error="should not be used")

    response, status = _call(app, api_missions.add_mission_definition_api,
                             body=_create_body())

    assert status == 200, response.get_json()
    assert calls == []


@pytest.mark.asyncio
async def test_channel_validation_is_guild_scoped_not_client_scoped(monkeypatch):
    """The module only ever asks Discord for the guild it is given — there is
    no code path where a body-supplied guild_id can be passed in."""
    import inspect
    signature = inspect.signature(
        channel_validation.validate_mission_channel)
    assert list(signature.parameters) == [
        "guild_id", "channel_id", "mission_type"]


# ═══════════════════════════════════════════════════════════════════════
# 8. F2 — fail closed, and the same rule on the slash-command path
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_create_fails_closed_without_a_bot_token(app, grant, monkeypatch):
    """No token ⇒ ownership cannot be established ⇒ refuse, never store.

    This is the security-critical branch: an unverifiable channel must not be
    written, and there is no environment in which the check silently passes.
    """
    grant()
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("DASHBOARD_DEMO_LOGIN", raising=False)

    response, status = _call(app, api_missions.add_mission_definition_api,
                             body=_create_body(channel_id="138001380001380001"))

    assert status == 400
    assert "no bot token" in response.get_json()["error"].lower()
    assert await _definition_count(GUILD_A) == 0


@pytest.mark.asyncio
async def test_no_channel_still_needs_no_validation(app, grant, monkeypatch):
    """The fail-closed branch must not block a mission with no restriction."""
    grant()
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("DASHBOARD_DEMO_LOGIN", raising=False)

    response, status = _call(app, api_missions.add_mission_definition_api,
                             body=_create_body())

    assert status == 200, response.get_json()
    assert await _definition_count(GUILD_A) == 1


@pytest.mark.asyncio
async def test_demo_guild_channels_are_checked_against_the_demo_list(
        app, grant, monkeypatch):
    """Demo mode is a synthetic guild with its own channel list — its ids are
    validated by the same code path, and an id outside that list is refused."""
    grant()
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.setenv("DASHBOARD_DEMO_LOGIN", "1")
    monkeypatch.setenv("DASHBOARD_DEMO_GUILD_ID", "900000000000000001")

    ok, err = channel_validation.validate_mission_channel(
        "900000000000000001", "980000000000000001", "messages")
    bad, bad_err = channel_validation.validate_mission_channel(
        "900000000000000001", "980000000000000009", "messages")

    assert (ok, err) == (True, None)
    assert bad is False and "not found in this server" in bad_err


@pytest.mark.asyncio
async def test_thread_channel_is_refused(app, grant, monkeypatch):
    grant()
    _serve_channels(monkeypatch, [_channel("138001380001380001", "chat",
                                           type_=11)])

    response, status = _call(app, api_missions.add_mission_definition_api,
                             body=_create_body(channel_id="138001380001380001"))

    assert status == 400
    assert "thread" in response.get_json()["error"].lower()
    assert await _definition_count(GUILD_A) == 0


def test_channel_kind_rule_is_one_shared_table():
    assert me.channel_kind_allowed("messages", "text") is True
    assert me.channel_kind_allowed("words", "forum") is True
    assert me.channel_kind_allowed("messages", "voice") is False
    assert me.channel_kind_allowed("voice_minutes", "voice") is True
    assert me.channel_kind_allowed("voice_minutes", "text") is False
    # Not channel-bound: the engine drops the channel, so nothing is restricted.
    assert me.channel_kind_allowed("daily_completions", "voice") is True


# ── the slash-command path must apply the same two rules ────────────────
class _FakeResponse:
    def __init__(self):
        self.sent = []

    async def send_message(self, content=None, **kwargs):
        self.sent.append(content)


class _FakeGuild:
    def __init__(self, guild_id):
        self.id = guild_id


class _FakeInteraction:
    def __init__(self, guild_id=GUILD_A):
        self.guild = _FakeGuild(guild_id)
        self.response = _FakeResponse()


def _fake_channel(cls, guild_id, name="chan"):
    channel = MagicMock(spec=cls)
    channel.guild = _FakeGuild(guild_id)
    channel.name = name
    channel.mention = f"#{name}"
    channel.id = 138001380001380001
    return channel


@pytest.fixture
def cog(monkeypatch):
    """The real /mission_create callback with the DB write intercepted."""
    created = []

    async def _record(guild_id, **kwargs):
        created.append((guild_id, kwargs))
        return 1

    monkeypatch.setattr(cog_missions, "create_definition", _record)
    # The reward/currency display is not what this test is about.
    monkeypatch.setattr(cog_missions, "reward_summary",
                        lambda *a, **k: "reward")
    return cog_missions.Missions.__new__(cog_missions.Missions), created


@pytest.mark.asyncio
async def test_slash_create_refuses_a_channel_from_another_guild(cog):
    instance, created = cog
    interaction = _FakeInteraction(GUILD_A)
    channel = _fake_channel(discord.TextChannel, GUILD_B)

    await cog_missions.Missions.mission_create.callback(
        instance, interaction, name="M", type="messages", target=5,
        reward_type="coins", reward_value="50", channel=channel)

    assert created == [], "a foreign channel must never reach the engine"
    assert "another server" in (interaction.response.sent[0] or "").lower()


@pytest.mark.asyncio
async def test_slash_create_refuses_a_channel_of_the_wrong_kind(cog):
    instance, created = cog
    interaction = _FakeInteraction(GUILD_A)
    channel = _fake_channel(discord.VoiceChannel, GUILD_A, "Voice")

    await cog_missions.Missions.mission_create.callback(
        instance, interaction, name="M", type="messages", target=5,
        reward_type="coins", reward_value="50", channel=channel)

    assert created == []
    assert "counts activity in" in (interaction.response.sent[0] or "")


@pytest.mark.asyncio
async def test_slash_create_refuses_a_thread(cog):
    instance, created = cog
    interaction = _FakeInteraction(GUILD_A)
    channel = _fake_channel(discord.Thread, GUILD_A, "thread")

    await cog_missions.Missions.mission_create.callback(
        instance, interaction, name="M", type="messages", target=5,
        reward_type="coins", reward_value="50", channel=channel)

    assert created == []
    assert "thread" in (interaction.response.sent[0] or "").lower()


@pytest.mark.asyncio
async def test_slash_create_accepts_a_matching_channel_of_this_guild(cog):
    instance, created = cog
    interaction = _FakeInteraction(GUILD_A)
    channel = _fake_channel(discord.TextChannel, GUILD_A, "general")

    await cog_missions.Missions.mission_create.callback(
        instance, interaction, name="M", type="messages", target=5,
        reward_type="coins", reward_value="50", channel=channel)

    assert len(created) == 1
    guild_id, kwargs = created[0]
    assert guild_id == GUILD_A
    assert kwargs["channel_id"] == channel.id


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", ["progress", "completion", "pending"])
async def test_slash_remove_refuses_a_mission_with_history(seed):
    """/mission_remove must obey the same guard as the dashboard: the Discord
    path calls the checked delete, so history cannot be destroyed there either.
    Runs the real engine (nothing mocked)."""
    instance = cog_missions.Missions.__new__(cog_missions.Missions)
    interaction = _FakeInteraction(GUILD_A)
    interaction.response.sent = []

    mission_id = await _definition(target=5)
    if seed == "progress":
        await _add_progress(mission_id, progress=2)
    elif seed == "completion":
        await _add_progress(mission_id, progress=5, completed=1)
    else:
        await _add_pending_reward(mission_id)

    await cog_missions.Missions.mission_remove.callback(
        instance, interaction, mission_id=mission_id)

    message = interaction.response.sent[0] or ""
    assert "was not deleted" in message
    assert "disabling it keeps that history" in message
    assert await _row(mission_id) is not None
    assert await _orphan_progress_count() == 0


@pytest.mark.asyncio
async def test_slash_remove_deletes_a_mission_without_history():
    instance = cog_missions.Missions.__new__(cog_missions.Missions)
    interaction = _FakeInteraction(GUILD_A)
    mission_id = await _definition()

    await cog_missions.Missions.mission_remove.callback(
        instance, interaction, mission_id=mission_id)

    assert "Removed mission" in (interaction.response.sent[0] or "")
    assert await _row(mission_id) is None


@pytest.mark.asyncio
async def test_slash_remove_reports_an_unknown_id():
    instance = cog_missions.Missions.__new__(cog_missions.Missions)
    interaction = _FakeInteraction(GUILD_A)

    await cog_missions.Missions.mission_remove.callback(
        instance, interaction, mission_id=987654321)

    assert "No mission #987654321 found" in (interaction.response.sent[0] or "")
