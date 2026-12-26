import json
import re
import aiosqlite
from datetime import datetime, timezone, timedelta
from database import DB_PATH
from utils.level_ops import enqueue_xp_grant, xp_amount_or_none
from utils.timezone import (
    get_cairo_daily_key, get_cairo_weekly_key,
    seconds_until_cairo_midnight, seconds_until_cairo_saturday,
    format_cairo_countdown, CAIRO_TZ,
)

# ═══════════════════════════════════════════════════════════════════════
# MISSIONS (Phase 6) — v2
#
# Gate note: STATUS.md's locked sequencing said Missions comes "after
# Trade is verified live." Trade shipped but is unverified as of this
# build — Dark explicitly chose to build Missions now anyway
# (override). Flagging here so a future session reading this file
# doesn't assume the gate was silently ignored/forgotten.
#
# Own standalone schema (own ensure_tables(), not in database.py's
# init_db()) — same pattern cogs/minigames.py and utils/trade_engine.py
# already established for exactly this reason (isolated, low-risk
# additions that don't touch the shared migration path).
#
# Trackable types, all sourced from events cogs/activity_engine.py
# already dispatches — no new tracking hooks needed:
#   messages          — +1 per on_activity_message
#   words             — +word_count per on_activity_message
#   voice_minutes     — +1 per on_activity_voice_tick
#   daily_completions — +1 per daily-period mission completed (chained
#                       from record_activities itself, so a weekly
#                       "Complete 5 daily missions" mission is just a
#                       normal definition; no separate subsystem)
#
# v2 additions (per the locked spec):
#   * Optional per-mission channel restriction (missions_definitions
#     .channel_id, NULL = counts anywhere). Existing rows migrate to
#     NULL and therefore keep their old "everywhere" behavior.
#   * record_activities() batches multiple counters from ONE event
#     (messages + words of the same chat message) into one definitions
#     query and one SQLite connection, instead of the v1 pattern of one
#     full record_activity() pass per counter.
#   * create/delete/toggle definitions live here (one validation +
#     write path) instead of being duplicated between the cog's slash
#     command and the dashboard API.
#   * Reset countdown helpers (display-only — the reset itself stays
#     the implicit period_key rollover, no timer job exists or is
#     needed).
#
# Reward is granted the instant a mission crosses its target (no
# separate "claim" step) — reuses utils/reward_engine.give_reward(),
# the same single grant path every other reward source in this
# project uses (shop, events, minigames, leveling).
#
# Daily/weekly reset is implicit: progress is keyed by
# (guild_id, user_id, mission_id, period_key), and period_key changes
# every day/week — a new period just means a fresh row starting at 0,
# no cron/reset job needed. "once" missions use a fixed period_key so
# they can only ever be completed a single time per member.
# ═══════════════════════════════════════════════════════════════════════

VALID_TYPES = ("messages", "words", "voice_minutes", "daily_completions")

VALID_PERIODS = ("daily", "weekly", "once")
VALID_REWARD_TYPES = ("coins", "diamonds", "xp", "role", "temp_role", "item")

# Types whose progress comes from an event that happened in a specific
# channel, and can therefore be restricted to one configured channel.
# daily_completions is triggered by mission completions (server-wide
# events, not channel-bound), so a channel restriction is meaningless
# for it and is ignored at counting time.
CHANNEL_BOUND_TYPES = ("messages", "words", "voice_minutes")

# Display-length caps, enforced at creation so no definition can grow
# past what the member display can safely render. These match the
# dashboard form's maxlengths — the slash command is the only other
# entry point, and both now agree. (v1 had no explicit cap; its
# display crashed on names over Discord's 256-char embed-field limit,
# so this is strictly tighter than what ever actually worked.)
MAX_NAME_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 200


async def ensure_tables():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS missions_definitions (
                id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id               INTEGER NOT NULL,
                name                   TEXT NOT NULL,
                description            TEXT,
                type                   TEXT NOT NULL,
                target                 INTEGER NOT NULL,
                period                 TEXT NOT NULL DEFAULT 'daily',
                reward_type            TEXT NOT NULL,
                reward_value           TEXT NOT NULL,
                reward_duration_hours  INTEGER,
                channel_id             INTEGER,
                enabled                INTEGER DEFAULT 1,
                created_at             TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_md_guild
            ON missions_definitions(guild_id)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS mission_progress (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id     INTEGER NOT NULL,
                user_id      INTEGER NOT NULL,
                mission_id   INTEGER NOT NULL,
                period_key   TEXT NOT NULL,
                progress     INTEGER NOT NULL DEFAULT 0,
                completed    INTEGER NOT NULL DEFAULT 0,
                completed_at TIMESTAMP,
                UNIQUE(guild_id, user_id, mission_id, period_key)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_mp_guild_mission_period
            ON mission_progress(guild_id, mission_id, period_key)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_mp_guild_user
            ON mission_progress(guild_id, user_id)
        """)
        # v2 migration: optional per-mission channel restriction. New
        # databases get the column from CREATE TABLE above; databases
        # created by v1 need the ALTER. Same idempotent PRAGMA guard
        # pattern database.py uses for guild_settings — and the same
        # tolerance: if the bot process and a dashboard request race
        # the very first migration, the loser's ALTER fails with
        # "duplicate column" and is safely swallowed, because the
        # column existing is all this migration needed. NULL (the
        # ALTER default) means "counts anywhere", so every pre-v2
        # mission keeps exactly its old behavior.
        try:
            cursor = await db.execute("PRAGMA table_info(missions_definitions)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "channel_id" not in cols:
                await db.execute(
                    "ALTER TABLE missions_definitions ADD COLUMN channel_id INTEGER")
        except Exception as e:
            print(f"[MISSIONS] channel_id migration: {e}")
        await db.commit()


def _saturday_of_cairo(dt: datetime) -> str:
    """Saturday starting the Cairo week containing dt."""
    return get_cairo_weekly_key(dt)


def get_period_key(period: str, now: datetime = None) -> str:
    # Calendar boundaries are Cairo (bot-wide canonical).
    # Storage stays UTC, but period keys are Cairo dates.
    now = now or datetime.now(timezone.utc)
    if period == "weekly":
        return get_cairo_weekly_key(now)
    if period == "once":
        return "once"
    return get_cairo_daily_key(now)


# ── Reset countdowns (display-only) ────────────────────────────────────
# The reset itself is the period_key rollover above; these helpers just
# answer "how long until the current period ends" for the member-facing
# display. Boundaries are Cairo (daily 00:00 Africa/Cairo, weekly
# Saturday 00:00 Africa/Cairo). Storage stays UTC.

def seconds_until_daily_reset(now: datetime = None) -> int:
    return seconds_until_cairo_midnight(now)


def seconds_until_weekly_reset(now: datetime = None) -> int:
    return seconds_until_cairo_saturday(now)


def format_reset_countdown(seconds: int) -> str:
    """H:MMH — e.g. '1:12H', '0:05H', '24:00H'. Never 0:00H while time remains."""
    return format_cairo_countdown(seconds)


# ── Definitions CRUD (single validation + write path — the cog's slash
#    commands and the dashboard API both call these, so the two surfaces
#    can't drift apart like v1's duplicated INSERTs could) ─────────────

def _validate_reward_value(reward_type: str, reward_value: str) -> str:
    if reward_type in ("coins", "diamonds", "xp"):
        try:
            amount = int(reward_value)
        except (TypeError, ValueError):
            raise ValueError(
                f"reward_value must be a number for {reward_type} rewards")
        if amount <= 0:
            raise ValueError(
                f"reward_value must be positive for {reward_type} rewards")
    elif reward_type in ("role", "temp_role"):
        try:
            int(reward_value)
        except (TypeError, ValueError):
            raise ValueError(
                "reward_value must be a Role ID for role rewards")
    return reward_value


# ─── Definition field policy (Mission Edit) ────────────────────────────
# Metadata edits are always safe: they change how a mission is described,
# never what it counts or pays. Everything that changes the meaning or the
# payout is editable ONLY while the mission has no activity at all, so an
# administrator can never re-price work members have already done.
MISSION_METADATA_FIELDS = ("name", "description")
MISSION_SENSITIVE_FIELDS = ("target", "reward_type", "reward_value",
                            "reward_duration_hours")
MISSION_EDITABLE_FIELDS = MISSION_METADATA_FIELDS + MISSION_SENSITIVE_FIELDS
# Immutable after creation by policy (not because the table forbids it):
# `type`/`period` would reinterpret existing progress, `channel_id` would
# redirect where future activity counted, and `enabled` already has its own
# toggle endpoint that this editor must not duplicate or bypass.
MISSION_IMMUTABLE_FIELDS = ("type", "period", "channel_id", "enabled")


def _normalize_name(name) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("name is required")
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError(
            f"name must be {MAX_NAME_LENGTH} characters or fewer")
    return name


def _normalize_description(description):
    description = (description or "").strip() or None
    if description and len(description) > MAX_DESCRIPTION_LENGTH:
        raise ValueError(
            f"description must be {MAX_DESCRIPTION_LENGTH} characters or fewer")
    return description


def _normalize_type(mtype) -> str:
    mtype = (mtype or "").lower().strip()
    if mtype not in VALID_TYPES:
        raise ValueError(f"type must be one of: {', '.join(VALID_TYPES)}")
    return mtype


def _normalize_period(period) -> str:
    period = (period or "daily").lower().strip()
    if period not in VALID_PERIODS:
        raise ValueError(f"period must be one of: {', '.join(VALID_PERIODS)}")
    return period


def _normalize_reward(reward_type, reward_value, reward_duration_hours):
    """Validate one reward triple. Shared by create and edit, so the two
    surfaces can never disagree about what a reward may be."""
    if reward_type not in VALID_REWARD_TYPES:
        raise ValueError(
            f"reward_type must be one of: {', '.join(VALID_REWARD_TYPES)}")
    reward_value = str(reward_value).strip() if reward_value is not None else ""
    if not reward_value:
        raise ValueError("reward_value is required")
    reward_value = _validate_reward_value(reward_type, reward_value)

    duration_hours = reward_duration_hours
    if duration_hours not in (None, ""):
        try:
            duration_hours = int(duration_hours)
        except (TypeError, ValueError):
            raise ValueError("reward_duration_hours must be a number")
        if duration_hours <= 0:
            raise ValueError("reward_duration_hours must be positive")
    else:
        duration_hours = None
    return reward_type, reward_value, duration_hours


def _normalize_target(target) -> int:
    """A mission target must be a genuine whole number. Booleans (True would
    silently become 1) and fractional values (2.9 would silently become 2)
    are refused rather than coerced. Accepted: ints, integral floats such as
    50.0, and strings of plain ASCII digits with an optional sign."""
    if isinstance(target, bool):
        raise ValueError("target must be a whole number")
    if isinstance(target, float):
        if not target.is_integer():          # also False for nan / inf
            raise ValueError("target must be a whole number")
        target = int(target)
    elif isinstance(target, str):
        text = target.strip()
        if not re.fullmatch(r"[+-]?[0-9]+", text):
            raise ValueError("target must be a number")
        target = int(text)
    elif not isinstance(target, int):
        raise ValueError("target must be a number")
    if target <= 0:
        raise ValueError("target must be positive")
    return target


# Which channel kinds a mission type can actually count activity in. One
# table, used by BOTH creation surfaces (dashboard F2 validation and
# /mission_create) so a mission can never be bound to a channel type it would
# silently never count in. Kinds are abstract ("text", "voice", …) because the
# dashboard sees Discord's numeric channel types while the slash command sees
# discord.py channel classes.
MISSION_CHANNEL_KINDS = {
    "messages": frozenset({"text", "announcement", "forum", "media"}),
    "words": frozenset({"text", "announcement", "forum", "media"}),
    "voice_minutes": frozenset({"voice", "stage"}),
}


def channel_kind_allowed(mtype, kind) -> bool:
    """True when ``mtype`` can count in a channel of ``kind``.

    A mission type that isn't channel-bound (daily_completions) — or a type
    the caller hasn't validated yet — is not restricted here; the type itself
    is rejected by _normalize_type().
    """
    allowed = MISSION_CHANNEL_KINDS.get(str(mtype or "").strip().lower())
    return True if allowed is None else str(kind or "") in allowed


def expected_channel_kinds(mtype) -> frozenset:
    """The kinds ``mtype`` can count in (empty = not channel-bound)."""
    return MISSION_CHANNEL_KINDS.get(str(mtype or "").strip().lower(),
                                     frozenset())


def _normalize_channel_id(mtype, channel_id):
    # daily_completions progress isn't channel-bound (see
    # CHANNEL_BOUND_TYPES), so a channel restriction would be a silent
    # no-op — drop it rather than storing a setting that can't work.
    if mtype == "daily_completions":
        return None
    if channel_id in (None, ""):
        return None
    try:
        return int(channel_id)
    except (TypeError, ValueError):
        raise ValueError("channel_id must be a channel ID")


async def ensure_item_reward_name(guild_id: int, reward_type: str,
                                  reward_value: str) -> None:
    """An item reward lands in the Inventory under this name, so it must not
    share it with a potion, title or role item (raises ValueError)."""
    if reward_type != "item":
        return
    from utils.item_identity import ensure_name_available, KIND_PLAIN
    await ensure_name_available(guild_id, reward_value, KIND_PLAIN)


async def create_definition(guild_id: int, *, name: str, mtype: str,
                            target: int, reward_type: str, reward_value: str,
                            period: str = "daily", description: str = None,
                            reward_duration_hours=None,
                            channel_id=None) -> int:
    """Validates and inserts one mission definition, returning its id.

    Raises ValueError with a member-facing message on bad input — the
    slash command turns that into an ephemeral reply, the API into a
    400. The normalizers below are shared with update_definition(), so
    creation and editing enforce exactly the same shape.

    ``channel_id`` is stored as given (only its numeric shape is checked
    here): this module has no Discord access, so CHANNEL OWNERSHIP and the
    channel's kind must be established by every caller before it gets here —
    dashboard/api/missions.py via dashboard/utils/channel_validation.py (F2),
    and cogs/missions.py::mission_create against the guild's resolved channel.
    A new caller that skips that check would let a mission point at a channel
    it can never count in."""
    name = _normalize_name(name)
    mtype = _normalize_type(mtype)
    period = _normalize_period(period)
    reward_type, reward_value, duration_hours = _normalize_reward(
        reward_type, reward_value, reward_duration_hours)
    target = _normalize_target(target)
    channel_id = _normalize_channel_id(mtype, channel_id)
    description = _normalize_description(description)

    await ensure_item_reward_name(guild_id, reward_type, reward_value)

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("""
            INSERT INTO missions_definitions
                (guild_id, name, description, type, target, period,
                 reward_type, reward_value, reward_duration_hours, channel_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (guild_id, name, description, mtype, target, period,
              reward_type, reward_value, duration_hours, channel_id))
        await db.commit()
        return cursor.lastrowid


async def delete_definition(guild_id: int, mission_id: int) -> bool:
    """Deletes a definition. Returns False when no such mission exists
    in this guild, so both admin surfaces can say so honestly instead
    of reporting success for a typo'd id."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "DELETE FROM missions_definitions WHERE id=? AND guild_id=?",
            (mission_id, guild_id))
        await db.commit()
        return cursor.rowcount > 0


async def set_definition_enabled(guild_id: int, mission_id: int,
                                 enabled: bool) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "UPDATE missions_definitions SET enabled=? "
            "WHERE id=? AND guild_id=?",
            (int(bool(enabled)), mission_id, guild_id))
        await db.commit()
        return cursor.rowcount > 0


# ─── Mission activity (edit / delete eligibility) ───────────────────────
def _pending_reward_mission_id(payload, guild_id: int):
    """The mission a parked reward belongs to, or None.

    Mission rewards are parked with an idempotency key of the shape
    ``mission:{guild}:{user}:{mission_id}:{period_key}`` (see
    record_activities below) — the only link a pending_rewards row keeps
    back to its definition. An unparseable payload cannot be attributed to
    any single mission, so it is not counted for one.
    """
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    parts = str(data.get("idempotency_key") or "").split(":")
    if len(parts) < 5 or parts[0] != "mission":
        return None
    try:
        if int(parts[1]) != int(guild_id):
            return None
        return int(parts[3])
    except (TypeError, ValueError):
        return None


async def _activity_on(db, guild_id: int, mission_id: int) -> dict:
    """Activity evidence for one definition, read on an OPEN connection so a
    caller's transaction sees (and blocks) concurrent progress writes."""
    cursor = await db.execute(
        "SELECT COUNT(*), COALESCE(SUM(completed), 0) FROM mission_progress "
        "WHERE guild_id=? AND mission_id=?", (guild_id, int(mission_id)))
    progress_rows, completed = await cursor.fetchone()
    cursor = await db.execute(
        "SELECT payload FROM pending_rewards WHERE guild_id=?", (guild_id,))
    pending = 0
    for (payload,) in await cursor.fetchall():
        if _pending_reward_mission_id(payload, guild_id) == int(mission_id):
            pending += 1
    return {
        "progress_rows": int(progress_rows or 0),
        "completed": int(completed or 0),
        "pending_rewards": pending,
        # A progress row is created by the first event that touches the
        # mission, even at 0 progress, so ANY row means the mission has been
        # live for at least one member and is conservatively "in use".
        "has_activity": bool(progress_rows or pending),
    }


async def definition_activity(guild_id: int, mission_id: int) -> dict:
    """Activity evidence for one definition (used by tests and callers that
    only need to explain a lock)."""
    async with aiosqlite.connect(DB_PATH) as db:
        return await _activity_on(db, guild_id, mission_id)


async def definition_activity_map(guild_id: int) -> dict:
    """{mission_id: activity} for every definition of a guild, in two
    queries — so the admin list can show which missions are locked without
    one query per row."""
    activity: dict[int, dict] = {}
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT mission_id, COUNT(*), COALESCE(SUM(completed), 0) "
            "FROM mission_progress WHERE guild_id=? GROUP BY mission_id",
            (guild_id,))
        for mission_id, rows, completed in await cursor.fetchall():
            activity[int(mission_id)] = {
                "progress_rows": int(rows or 0),
                "completed": int(completed or 0),
                "pending_rewards": 0,
            }
        cursor = await db.execute(
            "SELECT payload FROM pending_rewards WHERE guild_id=?", (guild_id,))
        for (payload,) in await cursor.fetchall():
            mission_id = _pending_reward_mission_id(payload, guild_id)
            if mission_id is None:
                continue
            entry = activity.setdefault(mission_id, {
                "progress_rows": 0, "completed": 0, "pending_rewards": 0})
            entry["pending_rewards"] += 1
    for entry in activity.values():
        entry["has_activity"] = bool(
            entry["progress_rows"] or entry["pending_rewards"])
    return activity


async def update_definition(guild_id: int, mission_id: int,
                            changes: dict) -> dict:
    """Apply one validated edit, or explain why it is refused.

    Returns ``{"ok": True, "changed": [...], "activity": {...},
    "definition": {...}}``, or ``{"ok": False, "code": "not_found"}`` /
    ``{"ok": False, "code": "has_activity", "activity": {...}}``.
    Malformed or disallowed fields raise ValueError (the API maps it to 400).

    The activity check and the UPDATE run inside ONE ``BEGIN IMMEDIATE``
    transaction, so the check cannot go stale: a progress write that
    committed first is always seen (and locks sensitive fields), and no
    writer can slip between the check and the write.

    Interaction with in-flight progress events: record_activities() reads the
    definitions list before it takes its write lock, so it re-reads the
    mission's row INSIDE its own BEGIN IMMEDIATE and uses that fresh target
    and reward (and skips a mission that was deleted or disabled meanwhile).
    This transaction and that one are serialized by SQLite's write lock, so
    an event always sees either the definition from before this edit or the
    one after it, never a stale copy. No version column is needed.
    """
    if not isinstance(changes, dict) or not changes:
        raise ValueError("no fields to update")
    blocked = sorted(k for k in changes if k in MISSION_IMMUTABLE_FIELDS)
    if blocked:
        raise ValueError("these fields are fixed after creation and cannot "
                         "be edited: " + ", ".join(blocked))
    unknown = sorted(k for k in changes if k not in MISSION_EDITABLE_FIELDS)
    if unknown:
        raise ValueError("fields that cannot be edited: " + ", ".join(unknown))

    edits = dict(changes)
    # Metadata is normalized before the write lock: a bad name/description is
    # a 400 that never touches the database.
    if "name" in edits:
        edits["name"] = _normalize_name(edits["name"])
    if "description" in edits:
        edits["description"] = _normalize_description(edits["description"])
    if "target" in edits:
        edits["target"] = _normalize_target(edits["target"])
    sensitive = any(k in edits for k in MISSION_SENSITIVE_FIELDS)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT * FROM missions_definitions WHERE id=? AND guild_id=?",
                (int(mission_id), guild_id))
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                return {"ok": False, "code": "not_found"}
            current = dict(zip([c[0] for c in cursor.description], row))

            activity = await _activity_on(db, guild_id, mission_id)
            if sensitive and activity["has_activity"]:
                await db.rollback()
                return {"ok": False, "code": "has_activity",
                        "activity": activity}

            if any(k in edits for k in ("reward_type", "reward_value",
                                        "reward_duration_hours")):
                reward_type, reward_value, duration_hours = _normalize_reward(
                    edits.get("reward_type", current["reward_type"]),
                    edits.get("reward_value", current["reward_value"]),
                    edits.get("reward_duration_hours",
                              current.get("reward_duration_hours")),
                )
                await ensure_item_reward_name(
                    guild_id, reward_type, reward_value)
                edits["reward_type"] = reward_type
                edits["reward_value"] = reward_value
                edits["reward_duration_hours"] = duration_hours

            # Column names come from the fixed allowlist above, never from
            # the request, so the statement cannot be built out of user text.
            assignments = ", ".join(f"{field}=?" for field in edits)
            params = list(edits.values()) + [int(mission_id), guild_id]
            cursor = await db.execute(
                "UPDATE missions_definitions SET " + assignments +
                " WHERE id=? AND guild_id=?", params)
            if cursor.rowcount < 1:
                await db.rollback()
                return {"ok": False, "code": "not_found"}
            await db.commit()
            return {"ok": True, "changed": sorted(edits),
                    "activity": activity,
                    "definition": {**current, **edits}}
        except BaseException:
            if db.in_transaction:
                await db.rollback()
            raise


async def delete_definition_checked(guild_id: int, mission_id: int) -> dict:
    """Delete a definition only while it has no history to orphan.

    Returns ``{"ok": True}``, or ``{"ok": False, "code": "not_found"}`` /
    ``{"ok": False, "code": "has_activity", "activity": {...}}``. The check
    and the DELETE share one ``BEGIN IMMEDIATE`` transaction, so a progress
    write cannot land between them.

    utils/mission_engine.delete_definition() stays as the raw primitive
    (existing callers/tests); every admin surface goes through this.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT id FROM missions_definitions WHERE id=? AND guild_id=?",
                (int(mission_id), guild_id))
            if await cursor.fetchone() is None:
                await db.rollback()
                return {"ok": False, "code": "not_found"}
            activity = await _activity_on(db, guild_id, mission_id)
            if activity["has_activity"]:
                await db.rollback()
                return {"ok": False, "code": "has_activity",
                        "activity": activity}
            await db.execute(
                "DELETE FROM missions_definitions WHERE id=? AND guild_id=?",
                (int(mission_id), guild_id))
            await db.commit()
            return {"ok": True}
        except BaseException:
            if db.in_transaction:
                await db.rollback()
            raise


async def get_definition(guild_id: int, mission_id: int):
    """One definition of this guild, or None. Guild scoping is part of the
    query, so a cross-guild id can never resolve."""
    query = "SELECT * FROM missions_definitions WHERE id=? AND guild_id=?"
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(query, (int(mission_id), guild_id))
        row = await cursor.fetchone()
        if row is None:
            return None
        return dict(zip([c[0] for c in cursor.description], row))


async def get_definitions(guild_id: int, enabled_only: bool = True) -> list[dict]:
    query = "SELECT * FROM missions_definitions WHERE guild_id = ?"
    if enabled_only:
        query += " AND enabled = 1"
    query += " ORDER BY id ASC"
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(query, (guild_id,))
        rows = await cursor.fetchall()
        cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


async def get_user_progress(guild_id: int, user_id: int) -> list[dict]:
    """
    Returns every enabled mission for the guild alongside this
    member's progress for its CURRENT period (a fresh 0/target row if
    they haven't touched it yet this period — nothing is written until
    record_activity() actually has progress to add).

    v2: one progress query for the whole member (period keys are at
    most three distinct values — daily/weekly/once) instead of one
    query per mission definition.
    """
    defs = await get_definitions(guild_id, enabled_only=True)
    if not defs:
        return []
    now = datetime.now(timezone.utc)
    key_by_mission = {d["id"]: get_period_key(d["period"], now) for d in defs}
    period_keys = list(set(key_by_mission.values()))

    async with aiosqlite.connect(DB_PATH) as db:
        placeholders = ",".join("?" * len(period_keys))
        cursor = await db.execute(f"""
            SELECT mission_id, period_key, progress, completed, completed_at
            FROM mission_progress
            WHERE guild_id=? AND user_id=? AND period_key IN ({placeholders})
        """, (guild_id, user_id, *period_keys))
        rows = {(r[0], r[1]): r for r in await cursor.fetchall()}

    result = []
    for d in defs:
        period_key = key_by_mission[d["id"]]
        row = rows.get((d["id"], period_key))
        result.append({
            **d, "period_key": period_key,
            "progress": row[2] if row else 0,
            "completed": bool(row[3]) if row else False,
            "completed_at": row[4] if row else None,
        })
    return result


def _passes_channel_filter(d: dict, channel_id: int | None) -> bool:
    """A mission restricted to a channel only counts activity in that
    channel; a mission with no channel counts anywhere. If the event
    carries no channel id at all (an orphaned thread whose parent is
    gone, a defensive caller), restricted missions are skipped rather
    than counted — counting them would silently widen the restriction.
    Non-channel-bound types (daily_completions) always pass."""
    if d["type"] not in CHANNEL_BOUND_TYPES:
        return True
    if not d.get("channel_id"):
        return True
    return channel_id is not None and d["channel_id"] == channel_id


async def record_activity(bot, guild_id: int, user_id: int,
                           mtype: str, amount: int,
                           channel_id: int | None = None) -> list[dict]:
    """Single-counter convenience wrapper (voice ticks, tests, and any
    future caller with one counter). Chat messages should use
    record_activities() so their messages+words counters share one
    definitions query and one connection."""
    return await record_activities(
        bot, guild_id, user_id, {mtype: amount}, channel_id=channel_id)


HELD_REWARD_NOTICE = ("Your mission is complete! Your reward is waiting for "
                      "delivery because of {cause}.")
# The hold notice used to say "because of an item conflict" for every reward
# type, which is only true on the item path: a held coins payout involves no
# item, and a role the bot cannot assign is not an item clash either. The
# cause is now chosen per type, and the fallback names no cause rather than a
# wrong one.
HELD_REWARD_CAUSE = {
    "item": "an item conflict",
    "level_claim": "an item conflict",
    "role": "a role assignment problem",
    "temp_role": "a role assignment problem",
}
HELD_REWARD_DEFAULT_CAUSE = "a payout problem"
# `/inventory` is where an item hold is visible; a currency or role hold is
# not on that page, so the pointer is only appended where it is true.
HELD_REWARD_INVENTORY_TYPES = frozenset({"item", "level_claim"})


async def _send_member_notice(bot, guild_id: int, user_id: int, text: str,
                              channel_id, *, kind: str) -> bool:
    """DM first, activity channel fallback. Best effort: never fails the caller."""
    try:
        guild = bot.get_guild(int(guild_id)) if bot else None
        member = guild.get_member(int(user_id)) if guild else None
        if member is not None:
            try:
                await member.send(text)
                return True
            except Exception:
                pass                          # DMs closed: fall back below
        channel = (guild.get_channel(int(channel_id))
                   if guild and channel_id else None)
        if channel is not None:
            await channel.send(f"<@{int(user_id)}> {text}")
            return True
    except Exception as exc:
        print(f"[MISSIONS] could not send the {kind} notice to "
              f"user={user_id} guild={guild_id}: {exc}")
    return False


async def _notify_held_reward(bot, guild_id: int, user_id: int,
                              definition: dict, channel_id) -> bool:
    """Tell the member their completed mission's reward is being held."""
    rtype = str(definition.get("reward_type") or "").strip().lower()
    cause = HELD_REWARD_CAUSE.get(rtype, HELD_REWARD_DEFAULT_CAUSE)
    hint = (" See `/inventory`."
            if rtype in HELD_REWARD_INVENTORY_TYPES else "")
    text = (f"**{definition.get('name')}** — "
            + HELD_REWARD_NOTICE.format(cause=cause)
            + " It will be delivered automatically once that is resolved; "
              "you do not need to do the mission again." + hint)
    return await _send_member_notice(
        bot, guild_id, user_id, text, channel_id, kind="held-reward")


async def _notify_unequipped_reward(bot, guild_id: int, user_id: int,
                                    definition: dict, warning: str,
                                    channel_id) -> bool:
    """Tell the member their earned permanent role is in /inventory, unequipped."""
    text = f"**{definition.get('name')}** — {warning}"
    return await _send_member_notice(
        bot, guild_id, user_id, text, channel_id, kind="unequipped-reward")


async def record_activities(bot, guild_id: int, user_id: int,
                            amounts: dict[str, int],
                            channel_id: int | None = None) -> list[dict]:
    """
    Adds progress to every enabled mission matching the given counters
    for this member's current period, granting rewards the instant a
    mission crosses its target. Each mission definition is updated in
    its own BEGIN IMMEDIATE transaction (mirrors
    utils/reward_engine.py's xp branch) so two events landing close
    together for the same member/mission can't both read pre-completion
    progress and both grant the reward.

    v2: all matching missions share ONE SQLite connection (per-mission
    transactions, one connect() instead of N), and rewards are granted
    after the write loop so one failing reward can't strand the
    remaining missions' progress.

    Returns the list of mission dicts newly completed by this call
    (including any chained daily_completions completions).
    """
    # Settle any one-shot award this member earned while a correction had them
    # fenced, BEFORE deciding whether a mission completes. This has to run even
    # when nothing matches below: the mission that earned a queued award is
    # already `completed`, so its own grant path will never execute again - only
    # a fresh activity can settle it. Cheap when nothing is queued.
    try:
        from utils.level_ops import drain_xp_grants
        await drain_xp_grants(guild_id, user_id, bot=bot)
    except Exception as e:
        # A drain failure must never stop progress being recorded.
        print(f"[MISSIONS] pending XP drain failed (guild={guild_id} "
              f"user={user_id}): {e}")

    amounts = {t: a for t, a in (amounts or {}).items()
               if a and a > 0 and t in VALID_TYPES}
    if not amounts:
        return []

    defs = await get_definitions(guild_id, enabled_only=True)
    matching = [d for d in defs
                if d["type"] in amounts and _passes_channel_filter(d, channel_id)]
    if not matching:
        return []

    now = datetime.now(timezone.utc)
    newly_completed = []
    # period_key per completed mission, so the reward below can be queued under
    # an idempotency key that names exactly this completion of exactly this
    # period. Kept beside the list rather than written into the definition dicts
    # because those are returned to (and rendered by) callers.
    period_keys: dict[int, str] = {}
    # Reward row id per completed mission, for every non-XP reward that was
    # parked in the same transaction as the completion. Delivered right after
    # the commit (below), and durable if that attempt or the process fails.
    parked: dict[int, int] = {}

    async with aiosqlite.connect(DB_PATH) as db:
        for d in matching:
            period_key = get_period_key(d["period"], now)
            await db.execute("BEGIN IMMEDIATE")
            try:
                # `matching` was read BEFORE this write lock, so an admin edit,
                # disable or delete (update_definition / set_definition_enabled /
                # delete_definition_checked, all write-locked too) may have
                # committed in between. Re-read the definition now that the lock
                # is held: nothing can change it until this transaction ends, so
                # the target and reward used below are exactly the ones in force
                # at commit. A mission that no longer exists (or was disabled)
                # records no progress and pays nothing - no orphan progress row,
                # no reward for a deleted mission. No schema change needed.
                cursor = await db.execute(
                    "SELECT name, target, reward_type, reward_value, "
                    "reward_duration_hours, enabled FROM missions_definitions "
                    "WHERE id=? AND guild_id=?", (d["id"], guild_id))
                fresh = await cursor.fetchone()
                if fresh is None or not fresh[5]:
                    await db.execute("ROLLBACK")
                    continue
                d = {**d, "name": fresh[0], "target": fresh[1],
                     "reward_type": fresh[2], "reward_value": fresh[3],
                     "reward_duration_hours": fresh[4]}
                cursor = await db.execute("""
                    SELECT progress, completed FROM mission_progress
                    WHERE guild_id=? AND user_id=? AND mission_id=? AND period_key=?
                """, (guild_id, user_id, d["id"], period_key))
                row = await cursor.fetchone()
                already_done = bool(row[1]) if row else False

                if already_done:
                    # Already completed this period — nothing left to
                    # do (no partial re-completion, no double reward).
                    await db.execute("ROLLBACK")
                    continue

                new_progress = (row[0] if row else 0) + amounts[d["type"]]
                just_completed = new_progress >= d["target"]

                await db.execute("""
                    INSERT INTO mission_progress
                        (guild_id, user_id, mission_id, period_key,
                         progress, completed, completed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, user_id, mission_id, period_key)
                    DO UPDATE SET
                        progress     = excluded.progress,
                        completed    = excluded.completed,
                        completed_at = excluded.completed_at
                """, (
                    guild_id, user_id, d["id"], period_key,
                    new_progress, int(just_completed),
                    now.isoformat() if just_completed else None,
                ))
                if just_completed and d["reward_type"] != "xp":
                    # Same crash window as the XP queue below, for every other
                    # reward type. Once `completed=1` commits this mission can
                    # never complete again, so a coins/diamonds/role/item grant
                    # attempted afterwards has exactly one chance: a refusal
                    # (item name clash, missing member, misconfigured role) or
                    # a crash in between loses the reward permanently. Parking
                    # the debt in the SAME transaction makes the completion and
                    # the debt land together; utils/pending_rewards then
                    # delivers it, retries refusals, and routes an unknown
                    # outcome to staff review. Existing table, existing API —
                    # no schema change, and no change to what a mission pays.
                    from utils.pending_rewards import park
                    try:
                        parked[d["id"]] = await park(
                            guild_id, user_id, d["reward_type"],
                            {
                                "amount": (d["reward_value"]
                                           if d["reward_type"] in ("coins", "diamonds") else None),
                                "role_id": (d["reward_value"]
                                            if d["reward_type"] in ("role", "temp_role") else None),
                                "item_name": (d["reward_value"]
                                              if d["reward_type"] == "item" else None),
                                "duration_hours": d.get("reward_duration_hours"),
                                "reason": f"Mission complete: {d['name']}",
                                "source": "mission",
                                "idempotency_key": (
                                    f"mission:{guild_id}:{user_id}:{d['id']}:"
                                    f"{period_key}"),
                            },
                            source="mission",
                            reason=f"Mission complete: {d['name']}",
                            error="Queued with the mission completion",
                            db=db,
                            # No attempt has happened yet: the first one is the immediate
                            # delivery right after this commits. Counting it this way keeps
                            # `attempts` identical to the pre-existing mission path, where
                            # the engine parked only after a refused first attempt.
                            attempts=0,
                        )
                    except Exception as exc:
                        # A DB fault here must not cost the member their progress: the
                        # completion still commits, and the reward falls back to the single
                        # post-commit attempt this path used before (printed, not durable).
                        print(f"[MISSIONS] could not park the reward for mission "
                              f"{d['id']} ({d['name']}) guild={guild_id} "
                              f"user={user_id}: {exc}")
                if just_completed and d["reward_type"] == "xp":
                    # Queue the award in the SAME transaction that commits the
                    # completion - this is the crash window. Once `completed=1`
                    # is committed, re-recording the activity can never complete
                    # this mission again, so a grant enqueued afterwards would
                    # be the mission's only chance: a crash in between would
                    # leave a completed mission whose XP was never recorded and
                    # can never be re-earned. One transaction means either both
                    # land or neither does, and the completion is then retried
                    # by the next activity. `INSERT OR IGNORE` keeps a later
                    # retry of this same period paying exactly once.
                    xp_amount = xp_amount_or_none(d["reward_value"])
                    if xp_amount is not None:
                        await enqueue_xp_grant(
                            guild_id, user_id, xp_amount,
                            idem_key=(f"mission:{guild_id}:{user_id}:"
                                      f"{d['id']}:{period_key}"),
                            source="mission",
                            reason=f"Mission complete: {d['name']}",
                            db=db)
                await db.commit()
            except Exception:
                # in_transaction guard: if BEGIN IMMEDIATE itself failed
                # (e.g. "database is locked" after the busy timeout), the
                # connection is NOT in a transaction and a bare ROLLBACK
                # would raise "cannot rollback - no transaction is
                # active", masking the real error. Only roll back when
                # there is actually something to roll back.
                if db.in_transaction:
                    await db.execute("ROLLBACK")
                raise

            if just_completed:
                newly_completed.append(d)
                period_keys[d["id"]] = period_key

    # Rewards AFTER the write loop (and outside the connection): a
    # broken reward config must not strand the remaining missions'
    # progress writes or the daily_completions chain below. The row is
    # already committed as completed, so this is grant-only territory —
    # same "a reward path must never crash the caller" stance the
    # prestige multiplier lookups in reward_engine take.
    for d in newly_completed:
        try:
            from utils.reward_engine import give_reward
            # The completion row above is already COMMITTED, so re-recording the
            # same activity will never complete this mission again. The reward
            # therefore has exactly one chance unless it is made durable: an XP
            # award refused by a correction's fence would be gone for good.
            # `idempotency_key` queues it and retries until it lands, and makes
            # a repeat of this same completion pay nothing.
            # Mission + period + member, for EVERY one-shot type: a role or
            # item reward the Inventory holds is the same single debt as an XP
            # award, and a replay of this completion must not park it twice.
            idem = (f"mission:{guild_id}:{user_id}:{d['id']}:"
                    f"{period_keys.get(d['id'])}")
            if d["id"] in parked:
                # Non-XP: the debt is already committed (step above), so this
                # is only the immediate delivery attempt. pending_rewards owns
                # the retry/needs_review/escalation rules and keeps the row as
                # the single ledger entry for this completion, so a refused
                # grant here can never be paid twice and never silently
                # disappears.
                from utils.pending_rewards import retry as retry_pending
                outcome = await retry_pending(
                    bot, guild_id=guild_id, user_id=user_id,
                    row_id=parked[d["id"]], details=True)
                details = outcome.get("details") or []
                if details:
                    result = details[0]["result"]
                else:
                    # The row is no longer `pending` (a concurrent sweep
                    # claimed it, or staff already decided it), so there is
                    # nothing to announce from here; the row is the record.
                    result = {"success": bool(outcome.get("delivered"))}
                if outcome.get("still_pending") and not result.get("pending"):
                    result = {**result, "pending": True}
                if outcome.get("delivered"):
                    # Paid on the spot: the row existed only as insurance
                    # against dying between the commit and this delivery, so
                    # it is dropped again. A row that is still outstanding
                    # (pending / needs_review) stays, which is the whole point.
                    from utils.pending_rewards import discard_delivered
                    await discard_delivered(
                        parked[d["id"]], guild_id=guild_id, user_id=user_id)
            elif d["reward_type"] == "xp":
                result = await give_reward(
                    bot, guild_id, user_id, "xp",
                    amount=d["reward_value"],
                    reason=f"Mission complete: {d['name']}",
                    source="mission",
                    idempotency_key=idem,
                )
            else:
                # Defensive: a reward type that somehow failed to park still
                # gets its single direct attempt rather than being skipped.
                result = await give_reward(
                    bot, guild_id, user_id, d["reward_type"],
                    amount=d["reward_value"] if d["reward_type"] in ("coins", "diamonds") else None,
                    role_id=d["reward_value"] if d["reward_type"] in ("role", "temp_role") else None,
                    item_name=d["reward_value"] if d["reward_type"] == "item" else None,
                    duration_hours=d.get("reward_duration_hours"),
                    reason=f"Mission complete: {d['name']}",
                    source="mission",
                    idempotency_key=idem,
                )
            if result.get("pending"):
                # Held, not lost (utils.pending_rewards). Said once, here: a
                # later retry goes through give_reward only, never this loop.
                await _notify_held_reward(bot, guild_id, user_id, d, channel_id)
            elif result.get("keep_unequipped") and result.get("warning"):
                await _notify_unequipped_reward(
                    bot, guild_id, user_id, d, result["warning"], channel_id)
            if not result.get("success"):
                print(f"[MISSIONS] Reward grant failed for mission "
                      f"{d['id']} ({d['name']}) guild={guild_id} "
                      f"user={user_id}: {result.get('error')}")
        except Exception as e:
            print(f"[MISSIONS] Reward grant raised for mission "
                  f"{d['id']} ({d['name']}) guild={guild_id} "
                  f"user={user_id}: {e}")

    # daily_completions chain: every daily-period mission that just
    # completed counts as one "daily mission completed" toward any
    # daily_completions missions. The recursive call grants its own
    # rewards and can chain again (a daily_completions mission with
    # period=daily completing IS a daily completion) — recursion is
    # naturally bounded because a mission can only complete once per
    # period_key and completed missions are skipped above.
    daily_done = [d for d in newly_completed if d["period"] == "daily"]
    if daily_done:
        chained = await record_activities(
            bot, guild_id, user_id,
            {"daily_completions": len(daily_done)})
        newly_completed.extend(chained)

    return newly_completed


async def get_recent_completions(guild_id: int, limit: int = 50) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("""
            SELECT mp.user_id, mp.period_key, mp.completed_at,
                   md.id, md.name, md.type, md.target,
                   md.reward_type, md.reward_value
            FROM mission_progress mp
            JOIN missions_definitions md ON mp.mission_id = md.id
            WHERE mp.guild_id = ? AND mp.completed = 1
            ORDER BY mp.completed_at DESC LIMIT ?
        """, (guild_id, limit))
        rows = await cursor.fetchall()
    return [{
        "user_id": r[0], "period_key": r[1], "completed_at": r[2],
        "mission_id": r[3], "mission_name": r[4], "type": r[5],
        "target": r[6], "reward_type": r[7], "reward_value": r[8],
    } for r in rows]
