"""ROLE REPLACEMENT — dashboard-configured keep/conflict role pairs.

Why this module exists
----------------------
An administrator declares one *keep* role ``A`` and one or more *conflicting*
roles ``B``/``C``. Whenever a member holds both sides of an enabled rule, the
keep role wins and the conflicting roles come off:

  * ``A`` granted while ``B`` is worn  -> remove only ``B``,
  * ``B`` granted while ``A`` is worn  -> remove only ``B`` (the newly
    conflicting role),
  * ``A`` and ``B`` granted in the same update -> ``A`` wins, ``B`` is removed,
  * a member joins (or already exists when a rule is created, edited, or
    enabled) holding both ``A`` and ``B`` -> bounded bot-side reconciliation
    removes only ``B``.

Live updates evaluate ONLY the roles that were ADDED by the update, so a
removal never re-enters the engine or cascades. Saving a rule from the
dashboard writes configuration + reconciliation state only; the bot process
owns the bounded, resumable member reconciliation scan. A scan that already
completed is re-armed once per bot process (startup catch-up), so role changes
that happened while the bot was offline are reconciled too.

Configuration/action ordering (cross-process)
---------------------------------------------
The dashboard (Flask) and the bot run as separate processes sharing one SQLite
database, so no in-memory lock in either process can serialize a configuration
write against a Discord removal in the other. The synchronization point is the
database commit:

  * ``save_rule`` / ``set_rule_enabled`` / ``delete_rule`` write the rule rows
    AND the reconcile-state ``rules_token`` in ONE ``BEGIN IMMEDIATE``
    transaction, so a save that returns success is a single committed change
    (WAL: any later read sees it).

  * Immediately before every ``remove_roles`` call — not per batch, per member
    only, or from a cached rule set — :func:`_committed_config_verdict` re-reads
    that committed state from one SQLite snapshot: the guild's ``rules_token``
    the batch was armed under, the rule row (present, enabled, same keep role)
    and the conflict link (the role is still one this rule displaces). Any
    mismatch aborts the action and the batch.

Guarantee: once a configuration update reports success, no removal that has not
already passed its guard read can begin under the superseded configuration; it
observes the new committed state and is refused.

Two different locks are involved, and only one of them is about members:

  * ``_guild_reconcile_lock`` serialises the reconciliation WORKER per guild, so
    one guild is never scanned by two batches at once. It says nothing about
    member events, which Discord dispatches concurrently.
  * ``_guild_removal_gate`` is the one that makes the ordering claim hold for
    every caller: the scan, ``on_member_update``/``on_member_join`` and the
    retry sweep all take it around the guard-read -> ``remove_roles`` window,
    so they cannot overlap even though they run in independent tasks.

What that buys: at most ONE removal per guild can be past its guard read when a
configuration change commits. That one is a bounded in-flight action, not a
cancellation - it may still land; it is detected by the post-action token
re-read, logged, and cannot repeat, because the next guard read sees the new
state. Nothing else is "sequential": events, the scan and the retry sweep run
concurrently, and only the guard->remove window is serialised.

Deliberately NOT a lock: holding a SQLite write transaction across the Discord
round-trip would block dashboard saves for the duration of an HTTP call (and
fail them on busy timeout, including inside a 429 retry). Reading committed
state is the strongest ordering guarantee available without a schema change,
and it adds no schema, no column and no new process.

Ownership
---------
This feature grants nothing; it removes a role some other system may still
justify. Before every removal it asks the same authority the rest of the bot
uses — :func:`utils.timed_ownership.role_still_entitled` — plus two sources the
feature itself can cause trouble for:

  * a live ``reaction_role_expiry`` obligation (a timed reaction role still
    owed to the member), and
  * a role another *reaction-role panel* (button or select menu) requires
    (removing it would trigger that panel's own dependent-role cascade).

If any of them still justifies the role, the role stays and the decision is
logged. That is why ``remove_old_reward_role`` (the Level-only exclusive
progression switch) is neither reused nor broadened here.

Verification
------------
Discord may refuse a removal (permissions, hierarchy) or accept it without the
member state actually changing. Every removal is confirmed against a fresh
``Guild.fetch_member`` read; an unconfirmed removal is recorded in
``role_replacement_pending`` and retried by :func:`retry_pending` until the
role is proven gone. Nothing is assumed.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone

import aiosqlite
import discord

from database import DB_PATH

# ── Schema ───────────────────────────────────────────────────────────────

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS role_replacement_rules (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id     INTEGER NOT NULL,
        keep_role_id INTEGER NOT NULL,
        enabled      INTEGER NOT NULL DEFAULT 1,
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL,
        UNIQUE (guild_id, keep_role_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rrr_guild
    ON role_replacement_rules (guild_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS role_replacement_conflicts (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id   INTEGER NOT NULL,
        rule_id    INTEGER NOT NULL,
        role_id    INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (guild_id, rule_id, role_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rrc_rule
    ON role_replacement_conflicts (rule_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS role_replacement_pending (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id   INTEGER NOT NULL,
        user_id    INTEGER NOT NULL,
        role_id    INTEGER NOT NULL,
        rule_id    INTEGER,
        attempts   INTEGER NOT NULL DEFAULT 1,
        last_error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (guild_id, user_id, role_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS role_replacement_reconcile_state (
        guild_id           INTEGER PRIMARY KEY,
        rules_token        TEXT NOT NULL,
        next_after_user_id INTEGER NOT NULL DEFAULT 0,
        status             TEXT NOT NULL,
        updated_at         TEXT NOT NULL
    )
    """,
)


async def ensure_role_replacement_schema(db) -> None:
    """Create the additive schema. Idempotent; touches no existing table."""
    for statement in SCHEMA_STATEMENTS:
        await db.execute(statement)
    await db.commit()


class RoleReplacementError(ValueError):
    """A configuration the feature refuses to store (message is user-facing)."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return (value or utcnow()).astimezone(timezone.utc).isoformat()


def _parse_stored_time(value) -> datetime | None:
    """Parse a timestamp this module wrote, or None when unreadable.

    Deliberately independent of the looser helpers used for user-configured
    values: retry scheduling compares against our own ``_iso()`` output, and an
    unparseable value must never silently postpone an obligation.
    """
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# ── Small parsing helpers ────────────────────────────────────────────────

MAX_SNOWFLAKE = 2 ** 63 - 1


def normalize_role_id(value) -> int:
    """A positive Discord snowflake, or :class:`RoleReplacementError`."""
    if isinstance(value, bool):
        raise RoleReplacementError("Role IDs must be numbers.")
    if isinstance(value, str):
        text = value.strip()
        if not text.isascii() or not text.isdigit():
            raise RoleReplacementError(f"'{value}' is not a valid role ID.")
        value = int(text)
    if not isinstance(value, int):
        raise RoleReplacementError(f"'{value}' is not a valid role ID.")
    if not 0 < value <= MAX_SNOWFLAKE:
        raise RoleReplacementError(f"'{value}' is not a valid role ID.")
    return int(value)


def _normalize_role_list(values, *, label: str) -> list[int]:
    if values in (None, ""):
        return []
    if isinstance(values, (str, int)):
        values = [values]
    if not isinstance(values, (list, tuple, set, frozenset)):
        raise RoleReplacementError(f"{label} must be a list of role IDs.")
    out: list[int] = []
    for raw in values:
        role_id = normalize_role_id(raw)
        if role_id in out:
            raise RoleReplacementError(
                f"The {label.lower()} list contains role {role_id} twice.")
        out.append(role_id)
    return out


# ── Validation ───────────────────────────────────────────────────────────

def _cycle_in(edges: dict[int, set[int]]) -> list[int] | None:
    """Return one directed cycle (as a node list) or None.

    ``edges`` maps a keep role to the roles it displaces. A cycle means two
    rules would each remove the other's keep role, so no member holding both
    could ever settle on a stable set.
    """
    WHITE, GREY, BLACK = 0, 1, 2
    colour = {node: WHITE for node in edges}
    for targets in edges.values():
        for node in targets:
            colour.setdefault(node, WHITE)
    stack: list[int] = []

    def visit(node: int) -> list[int] | None:
        colour[node] = GREY
        stack.append(node)
        for nxt in sorted(edges.get(node, ())):
            state = colour.get(nxt, WHITE)
            if state == GREY:
                return stack[stack.index(nxt):] + [nxt]
            if state == WHITE:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        colour[node] = BLACK
        return None

    for node in sorted(colour):
        if colour[node] == WHITE:
            found = visit(node)
            if found:
                return found
    return None


async def _reaction_owned_role_ids(db, guild_id: int, role_ids,
                                   all_panels: bool = False) -> set[int]:
    """Conflicting roles that a reaction-role panel MANAGES in this guild.

    ``cogs/reactionroles.py`` writes a ``reaction_role_expiry`` row only when a
    panel option configured a duration, so an **untimed** reaction role leaves
    no ownership record at all - the grant exists only as the Discord role on
    the member. Such a grant can never be proven replaceable, so a role any
    reaction-role button or select-menu option manages is refused as a conflict
    target at validation time rather than being half-honoured (and removed from
    a member who claimed it).

    ``all_panels=True`` widens the question from "is role X granted by a panel"
    to "does anything in this guild's reaction-role configuration reference
    role X", including ``required_role_id`` gates on buttons and select-menu
    options. Those must be refused too: removing a gate role triggers that
    panel's cascade, which would strip the member's dependent roles - an effect
    of another system caused by us.
    """
    wanted = {int(r) for r in role_ids or ()}
    if not wanted:
        return set()
    placeholders = ",".join("?" for _ in wanted)
    ordered = sorted(wanted)
    found: set[int] = set()
    try:
        cursor = await db.execute(
            f"SELECT DISTINCT role_id FROM reaction_roles "
            f"WHERE guild_id=? AND role_id IN ({placeholders})",
            (int(guild_id), *ordered))
        found |= {int(r[0]) for r in await cursor.fetchall()
                  if r[0] is not None}
        if all_panels:
            cursor = await db.execute(
                f"SELECT DISTINCT required_role_id FROM reaction_roles "
                f"WHERE guild_id=? AND required_role_id IN ({placeholders})",
                (int(guild_id), *ordered))
            found |= {int(r[0]) for r in await cursor.fetchall()
                      if r[0] is not None}
    except aiosqlite.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise

    try:
        cursor = await db.execute(
            f"SELECT DISTINCT o.role_id FROM reaction_role_select_options o "
            f"JOIN reaction_role_selects s ON s.id = o.select_id "
            f"WHERE s.guild_id=? AND o.role_id IN ({placeholders})",
            (int(guild_id), *ordered))
        found |= {int(r[0]) for r in await cursor.fetchall()
                  if r[0] is not None}
        if all_panels:
            cursor = await db.execute(
                f"SELECT DISTINCT o.required_role_id FROM reaction_role_select_options o "
                f"JOIN reaction_role_selects s ON s.id = o.select_id "
                f"WHERE s.guild_id=? AND o.required_role_id IN ({placeholders})",
                (int(guild_id), *ordered))
            found |= {int(r[0]) for r in await cursor.fetchall()
                      if r[0] is not None}
    except aiosqlite.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
    return found


async def validate_rule(guild_id: int, keep_role_id, conflict_role_ids,
                        existing_rules, db,
                        *, rule_id: int | None = None) -> tuple[int, list[int]]:
    """Validate one rule against the guild's other rules.

    ``existing_rules`` is what :func:`list_rules` returns, and ``db`` an open
    connection so the reaction-role read and the configuration write share one
    snapshot. Returns ``(keep_role_id, conflict_ids)`` normalised, or raises
    :class:`RoleReplacementError` with an actionable message.

    Rejected, because they cannot be honoured predictably: an empty conflict
    list, a role on both sides of ONE rule, duplicate conflict entries, a second
    rule for the same keep role, a conflicting role managed by a reaction-role
    panel, and any directed cycle across rules.

    A CHAIN is accepted: ``A`` may displace ``B`` while ``B`` displaces ``D``
    (``A > B > D``). That is a priority ordering, not a contradiction - the
    graph stays acyclic, and a removal never re-enters the engine, so the chain
    cannot loop. Only a real directed cycle (``A > B > A``) is refused.
    """
    keep = normalize_role_id(keep_role_id)
    conflicts = _normalize_role_list(conflict_role_ids, label="Conflicting roles")

    if not conflicts:
        raise RoleReplacementError("At least one conflicting role is required.")
    if keep in conflicts:
        raise RoleReplacementError(
            f"Role {keep} cannot be both the keep role and a conflicting role.")

    others = [rule for rule in existing_rules or ()
              if rule_id is None
              or int(rule.get("id") or 0) != int(rule_id)]

    for rule in others:
        if int(rule.get("keep_role_id") or 0) == keep:
            raise RoleReplacementError(
                f"A rule for keep role {keep} already exists. "
                f"Edit that rule instead.")
    edges: dict[int, set[int]] = {}
    for rule in others:
        edges.setdefault(int(rule["keep_role_id"]), set()).update(
            int(r) for r in rule.get("conflict_role_ids") or ())
    edges.setdefault(keep, set()).update(conflicts)

    cycle = _cycle_in(edges)
    if cycle:
        path = " -> ".join(str(node) for node in cycle)
        raise RoleReplacementError(
            f"This configuration is cyclic ({path}): each rule would remove "
            f"the other's keep role. Remove one of the rules first.")

    reaction_owned = await _reaction_owned_role_ids(
        db, guild_id, conflicts, all_panels=True)
    if reaction_owned:
        listed = ", ".join(str(r) for r in sorted(reaction_owned))
        raise RoleReplacementError(
            f"Role(s) {listed} are managed by a reaction-role panel. An untimed "
            f"reaction role keeps no ownership record, so this feature cannot "
            f"prove it is safe to remove. Take those roles out of the "
            f"conflicting list.")

    return keep, conflicts


# ── Reconciliation state & rules token ───────────────────────────────────

# Members evaluated per tick, per guild (the 15-second reconcile loop).
#
# ``Guild.fetch_members(limit=N)`` is ONE HTTP request per page for any N up to
# 1000, so a larger page means FEWER requests for the same members and a larger
# response payload each - not less network traffic. At this page size the scan
# covers ~250 members per 15 s, i.e. about 1,000 members per minute.
RECONCILE_PAGE_SIZE = 250

# Removal actions attempted per tick, per guild: at most 25 per 15 s, i.e. at
# most 100 removal attempts per minute. Each action is at most fetch_member +
# remove_roles + fetch_member, so this is the throttle that keeps a large guild
# away from the role-edit rate limits. It is independent of the page size: a
# bigger page does not raise the write rate.
#
# The budget is charged by work that costs something outside this process: a
# removal issued to Discord (removed / failed / unconfirmed) or a retry
# obligation written to the pending table (blocked / unverified). Outcomes that
# neither write to Discord nor create an obligation - kept by ownership, role
# already gone, keep role gone, member gone - are free. Charging those was what
# let one member's non-actionable conflicts eat the whole budget and stop the
# scan (see ``reconcile_member``).
RECONCILE_MAX_ACTIONS = 25

# Historical name of the "members evaluated per tick" argument. Kept as the
# default so existing callers and tests keep their meaning.
RECONCILE_BATCH_SIZE = RECONCILE_PAGE_SIZE

# Retry backoff for removals Discord never confirmed. Attempts 1 and 2 are
# retried on the next sweep; from the third failure each further failure
# doubles the wait, capped so a permanent block still gets re-tested daily-ish
# without burning Discord calls in the meantime.
RETRY_BASE_DELAY_SECONDS = 10 * 60
RETRY_MAX_DELAY_SECONDS = 6 * 60 * 60

# Rotating window over ``role_replacement_pending`` used by the retry sweep, so
# a block of rows that can never be attempted cannot hide the rest of the queue
# behind an `ORDER BY id LIMIT n` head. Process-local on purpose: losing it on
# restart only restarts the rotation, and every row is still visited within
# ceil(pending / limit) sweeps.
_RETRY_WINDOW_OFFSET = 0


def compute_rules_token(rules: list[dict]) -> str:
    """Deterministic fingerprint of the currently enabled rule configuration.

    Changing any enabled rule's ``id``, ``keep_role_id``, or conflict role set —
    or enabling/disabling/creating/deleting a rule — produces a distinct token
    so any in-progress reconciliation cursor is invalidated and restarts safely
    from ``next_after_user_id = 0``. Returns ``""`` when no rules are enabled.
    """
    canonical = sorted(
        (
            int(r["id"]),
            int(r["keep_role_id"]),
            sorted({int(cid) for cid in (r.get("conflict_role_ids") or ())}),
        )
        for r in (rules or ())
        if r.get("enabled")
    )
    if not canonical:
        return ""
    payload = json.dumps(canonical, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


async def _fetch_guild_rules_in_tx(db, guild_id: int) -> list[dict]:
    cursor = await db.execute(
        "SELECT id, keep_role_id, enabled FROM role_replacement_rules "
        "WHERE guild_id=? ORDER BY id ASC", (int(guild_id),))
    rule_rows = await cursor.fetchall()
    if not rule_rows:
        return []
    conflict_rows: dict[int, list[int]] = {}
    cursor = await db.execute(
        "SELECT rule_id, role_id FROM role_replacement_conflicts "
        "WHERE guild_id=? ORDER BY id ASC", (int(guild_id),))
    for rid, role in await cursor.fetchall():
        conflict_rows.setdefault(int(rid), []).append(int(role))
    return [{
        "id": int(r[0]),
        "keep_role_id": int(r[1]),
        "enabled": bool(r[2]),
        "conflict_role_ids": conflict_rows.get(int(r[0]), []),
    } for r in rule_rows]


async def _sync_reconcile_state_in_tx(db, guild_id: int, now: str) -> str:
    """Ensure ``role_replacement_reconcile_state`` matches current enabled rules.

    Must be called inside an open write transaction on ``db``.
    - If no enabled rules remain: marks status ``idle``, ``rules_token=''``,
      ``next_after_user_id=0``.
    - If ``rules_token`` changed relative to the stored state: resets
      ``next_after_user_id=0`` and sets ``status='pending'``.
    - If ``rules_token`` is unchanged: leaves existing cursor/status intact.
    """
    gid = int(guild_id)
    rules = await _fetch_guild_rules_in_tx(db, gid)
    token = compute_rules_token(rules)
    cursor = await db.execute(
        "SELECT rules_token, next_after_user_id, status "
        "FROM role_replacement_reconcile_state WHERE guild_id=?",
        (gid,))
    existing = await cursor.fetchone()

    if not token:
        await db.execute(
            """
            INSERT INTO role_replacement_reconcile_state
                (guild_id, rules_token, next_after_user_id, status, updated_at)
            VALUES (?, '', 0, 'idle', ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                rules_token        = '',
                next_after_user_id = 0,
                status             = 'idle',
                updated_at         = excluded.updated_at
            """,
            (gid, now))
        return ""

    if existing is None or str(existing[0]) != token:
        await db.execute(
            """
            INSERT INTO role_replacement_reconcile_state
                (guild_id, rules_token, next_after_user_id, status, updated_at)
            VALUES (?, ?, 0, 'pending', ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                rules_token        = excluded.rules_token,
                next_after_user_id = 0,
                status             = 'pending',
                updated_at         = excluded.updated_at
            """,
            (gid, token, now))
    return token


async def get_reconcile_state(guild_id: int) -> dict | None:
    """Return the persisted reconciliation state for ``guild_id``, or None."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT guild_id, rules_token, next_after_user_id, status, updated_at "
            "FROM role_replacement_reconcile_state WHERE guild_id=?",
            (int(guild_id),))
        row = await cursor.fetchone()
    if not row:
        return None
    return {
        "guild_id": int(row[0]),
        "rules_token": str(row[1]),
        "next_after_user_id": int(row[2]),
        "status": str(row[3]),
        "updated_at": str(row[4]),
    }


# ── Persistence ──────────────────────────────────────────────────────────

async def list_rules(guild_id: int) -> list[dict]:
    """Every rule for one guild, oldest first, with its conflicting role IDs."""
    async with aiosqlite.connect(DB_PATH) as db:
        return await _fetch_guild_rules_in_tx(db, int(guild_id))


async def get_rule(guild_id: int, rule_id: int) -> dict | None:
    for rule in await list_rules(guild_id):
        if rule["id"] == int(rule_id):
            return rule
    return None


async def save_rule(guild_id: int, keep_role_id, conflict_role_ids, *,
                    rule_id: int | None = None, enabled: int | bool = 1) -> dict:
    """Create or replace one rule and mark bot reconciliation state.

    Runs in a single ``BEGIN IMMEDIATE`` transaction so two dashboard saves
    cannot interleave into an invalid (cyclic) pair, replacing the conflicting
    set and updating ``role_replacement_reconcile_state`` atomically. The
    dashboard never scans members directly; the bot process owns reconciliation.
    """
    gid = int(guild_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            existing = await _fetch_guild_rules_in_tx(db, gid)

            keep, conflicts = await validate_rule(
                gid, keep_role_id, conflict_role_ids, existing, db,
                rule_id=rule_id)

            now = _iso()
            if rule_id is None:
                cursor = await db.execute(
                    "INSERT INTO role_replacement_rules "
                    "(guild_id, keep_role_id, enabled, created_at, updated_at) "
                    "VALUES (?,?,?,?,?)",
                    (gid, keep, int(bool(enabled)), now, now))
                new_id = int(cursor.lastrowid)
            else:
                new_id = int(rule_id)
                cursor = await db.execute(
                    "UPDATE role_replacement_rules "
                    "SET keep_role_id=?, enabled=?, updated_at=? "
                    "WHERE id=? AND guild_id=?",
                    (keep, int(bool(enabled)), now, new_id, gid))
                if not cursor.rowcount:
                    await db.execute("ROLLBACK")
                    raise RoleReplacementError("That rule no longer exists.")
                await db.execute(
                    "DELETE FROM role_replacement_conflicts "
                    "WHERE guild_id=? AND rule_id=?", (gid, new_id))

            await db.executemany(
                "INSERT INTO role_replacement_conflicts "
                "(guild_id, rule_id, role_id, created_at) VALUES (?,?,?,?)",
                [(gid, new_id, role_id, now) for role_id in conflicts])
            await _sync_reconcile_state_in_tx(db, gid, now)
            await db.commit()
        except BaseException:
            try:
                await db.execute("ROLLBACK")
            except Exception:
                pass
            raise
    return {"id": new_id, "keep_role_id": keep,
            "conflict_role_ids": conflicts, "enabled": bool(enabled)}


async def set_rule_enabled(guild_id: int, rule_id: int, enabled: bool) -> bool:
    """Toggle a rule and sync reconciliation state. True when the row existed."""
    gid = int(guild_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            now = _iso()
            cursor = await db.execute(
                "UPDATE role_replacement_rules SET enabled=?, updated_at=? "
                "WHERE id=? AND guild_id=?",
                (int(bool(enabled)), now, int(rule_id), gid))
            if not cursor.rowcount:
                await db.execute("ROLLBACK")
                return False
            await _sync_reconcile_state_in_tx(db, gid, now)
            await db.commit()
            return True
        except BaseException:
            try:
                await db.execute("ROLLBACK")
            except Exception:
                pass
            raise


async def delete_rule(guild_id: int, rule_id: int) -> bool:
    """Delete one rule and its conflicts, syncing reconciliation state."""
    gid = int(guild_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            now = _iso()
            cursor = await db.execute(
                "DELETE FROM role_replacement_rules WHERE id=? AND guild_id=?",
                (int(rule_id), gid))
            if not cursor.rowcount:
                await db.execute("ROLLBACK")
                return False
            await db.execute(
                "DELETE FROM role_replacement_conflicts "
                "WHERE guild_id=? AND rule_id=?", (gid, int(rule_id)))
            await _sync_reconcile_state_in_tx(db, gid, now)
            await db.commit()
        except BaseException:
            try:
                await db.execute("ROLLBACK")
            except Exception:
                pass
            raise
    return True


async def load_enabled_rules(guild_id: int) -> dict[str, dict]:
    """Runtime view: role ID -> rule, split by the side of the pair.

    Read from the database on every call. That is deliberately not cached: a
    dashboard save must be visible to the bot immediately, with no restart and
    no cross-process invalidation protocol.
    """
    rules = await list_rules(guild_id)
    keep: dict[int, dict] = {}
    conflict: dict[int, list[dict]] = {}
    for rule in rules:
        if not rule["enabled"]:
            continue
        view = {"id": rule["id"], "keep_role_id": rule["keep_role_id"],
                "conflict_role_ids": tuple(rule["conflict_role_ids"])}
        keep[view["keep_role_id"]] = view
        for role_id in view["conflict_role_ids"]:
            conflict.setdefault(role_id, []).append(view)
    return {"keep": keep, "conflict": conflict}


# ── Ownership gate ───────────────────────────────────────────────────────

class _Absent:
    """Sentinel: Discord confirmed the member is not in the guild."""


MEMBER_ABSENT = _Absent()


async def _fetch_member(guild, user_id: int):
    """A fresh gateway read of the member: object, ``MEMBER_ABSENT``, or None.

    None means "could not verify" and is never read as absence or as success.
    """
    fetch = getattr(guild, "fetch_member", None)
    if not callable(fetch):
        return None
    try:
        return await fetch(int(user_id))
    except discord.NotFound:
        return MEMBER_ABSENT
    except Exception:
        return None


def _role_ids(roles) -> set[int]:
    out: set[int] = set()
    for role in roles or ():
        raw = getattr(role, "id", role)
        try:
            out.add(int(raw))
        except (TypeError, ValueError):
            continue
    return out


def _parse_time(value):
    from utils.timed_ownership import parse_time
    return parse_time(value)


async def _reaction_expiry_hold(guild_id: int, user_id: int,
                                role_id: int) -> str | None:
    """A timed reaction role this member is still owed for ``role_id``."""
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT expires_at FROM reaction_role_expiry "
                "WHERE guild_id=? AND user_id=? AND role_id=? AND user_id != 0",
                (int(guild_id), int(user_id), int(role_id)))
            rows = await cursor.fetchall()
    except aiosqlite.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return None
        raise
    now = utcnow()
    for (expires_at,) in rows:
        parsed = _parse_time(expires_at)
        if parsed is not None and parsed > now:
            return "a timed reaction role is still active for it"
    return None


async def _reaction_requirement_hold(guild_id: int, role_id: int,
                                     member) -> str | None:
    """Removing ``role_id`` would strip dependent reaction roles from this member."""
    held = _role_ids(getattr(member, "roles", ()))
    if not held:
        return None
    dependent: set[int] = set()
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            cursor = await db.execute(
                "SELECT DISTINCT role_id FROM reaction_roles "
                "WHERE guild_id=? AND required_role_id=?",
                (int(guild_id), int(role_id)))
            dependent |= {int(r[0]) for r in await cursor.fetchall()
                          if r and r[0] is not None}
        except aiosqlite.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
        try:
            cursor = await db.execute(
                "SELECT DISTINCT o.role_id FROM reaction_role_select_options o "
                "JOIN reaction_role_selects s ON s.id = o.select_id "
                "WHERE s.guild_id=? AND o.required_role_id=?",
                (int(guild_id), int(role_id)))
            dependent |= {int(r[0]) for r in await cursor.fetchall()
                          if r and r[0] is not None}
        except aiosqlite.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
    remaining = dependent & held
    if remaining:
        return ("a reaction-role panel requires it for role(s) "
                f"{', '.join(str(r) for r in sorted(remaining))}")
    return None


class OwnershipUnavailable(RuntimeError):
    """An ownership source could not be read, so nothing may be removed.

    Deliberately NOT the same answer as "entitled" or "not entitled": the
    caller must keep the role AND keep the pending retry, because the question
    was never answered rather than answered "no".
    """

    def __init__(self, reason: str):
        RuntimeError.__init__(self, reason)
        self.reason = reason


async def role_removal_verdict(guild_id: int, user_id: int, role_id: int,
                               *, bot=None, member=None) -> str | None:
    """Why this role must stay, or None when Role Replacement may remove it.

    Returns a *confirmed* reason (another system still owns the role) or None.
    A source that cannot be read raises :class:`OwnershipUnavailable` instead of
    being flattened into either answer: "we could not check" is neither
    permission to remove nor proof that nobody else grants the role.
    """
    from utils.timed_ownership import role_still_entitled

    try:
        reason = await role_still_entitled(
            int(guild_id), int(user_id), int(role_id), bot=bot, member=member)
    except Exception as exc:  # includes EntitlementCheckError
        raise OwnershipUnavailable(f"ownership could not be verified ({exc})")
    if reason:
        return reason

    for check_fn in (
        lambda: _reaction_expiry_hold(int(guild_id), int(user_id), int(role_id)),
        lambda: _reaction_requirement_hold(int(guild_id), int(role_id), member),
    ):
        try:
            reason = await check_fn()
        except Exception as exc:
            raise OwnershipUnavailable(f"ownership could not be verified ({exc})")
        if reason:
            return reason
    return None


async def _committed_config_verdict(guild_id: int, *, token: str | None = None,
                                    rule_id: int | None = None,
                                    keep_role_id: int | None = None,
                                    role_id: int | None = None) -> str | None:
    """Cross-process guard read taken immediately before a removal starts.

    Everything the removal depends on is read from ONE SQLite snapshot, i.e.
    from state the dashboard process has **committed** — SQLite readers never
    see an uncommitted write, and in WAL mode a commit is visible to the next
    read of any connection. So a configuration change that already returned
    success is seen here regardless of which process made it, which no
    in-memory lock could promise.

    Checked, in one read transaction:

    * ``rules_token`` of the guild — a mismatch means every rule in force when
      the batch was armed has been superseded (created, edited, enabled,
      disabled or deleted). ``token=None`` skips this arm; the event path and
      the retry sweep have no batch token, and the rule-row checks below are
      what they need.
    * the rule row — still present, still enabled, same keep role.
    * the conflict link — the role is still one this rule displaces.

    Returns a human-readable reason when the removal must not start, or None.
    """
    gid = int(guild_id)
    async with aiosqlite.connect(DB_PATH) as db:
        # One explicit read transaction: the three answers must come from the
        # same committed snapshot, not from three different ones.
        await db.execute("BEGIN")
        try:
            if token is not None:
                cursor = await db.execute(
                    "SELECT rules_token FROM role_replacement_reconcile_state "
                    "WHERE guild_id=?", (gid,))
                row = await cursor.fetchone()
                committed = "" if row is None else str(row[0])
                if committed != str(token):
                    return "the rule configuration changed"

            if rule_id is not None:
                cursor = await db.execute(
                    "SELECT enabled, keep_role_id FROM role_replacement_rules "
                    "WHERE id=? AND guild_id=?", (int(rule_id), gid))
                row = await cursor.fetchone()
                if row is None:
                    return "the rule was deleted"
                if not int(row[0]):
                    return "the rule was disabled"
                if keep_role_id is not None and int(row[1]) != int(keep_role_id):
                    return "the rule's keep role changed"
                if role_id is not None:
                    cursor = await db.execute(
                        "SELECT 1 FROM role_replacement_conflicts "
                        "WHERE guild_id=? AND rule_id=? AND role_id=?",
                        (gid, int(rule_id), int(role_id)))
                    if await cursor.fetchone() is None:
                        return ("the role is no longer one of this rule's "
                                "conflicting roles")
        finally:
            try:
                await db.execute("COMMIT")
            except Exception:
                pass
    return None


# ── Pending (unconfirmed) removals ───────────────────────────────────────

async def _record_pending(guild_id: int, user_id: int, role_id: int, *,
                          rule_id: int | None, error: str) -> None:
    """Record (or bump) the retry marker for one unconfirmed removal.

    This is the ONLY place that increments ``attempts`` and refreshes
    ``updated_at``, and it runs exactly once per removal attempt that did not
    end in a confirmed removal. The due time of the next attempt is therefore
    ``updated_at + retry_delay(attempts)``; see :func:`retry_due`.
    """
    now = _iso()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO role_replacement_pending
                (guild_id, user_id, role_id, rule_id, attempts, last_error,
                 created_at, updated_at)
            VALUES (?,?,?,?,1,?,?,?)
            ON CONFLICT(guild_id, user_id, role_id) DO UPDATE SET
                attempts   = role_replacement_pending.attempts + 1,
                last_error = excluded.last_error,
                rule_id    = excluded.rule_id,
                updated_at = excluded.updated_at
            """,
            (int(guild_id), int(user_id), int(role_id), rule_id,
             str(error)[:500], now, now))
        await db.commit()


async def _clear_pending(guild_id: int, user_id: int, role_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "DELETE FROM role_replacement_pending "
            "WHERE guild_id=? AND user_id=? AND role_id=?",
            (int(guild_id), int(user_id), int(role_id)))
        await db.commit()
        return bool(cursor.rowcount)


async def _clear_member_pending(guild_id: int, user_id: int) -> int:
    """Drop every retry row of one member in a single statement."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "DELETE FROM role_replacement_pending WHERE guild_id=? AND user_id=?",
            (int(guild_id), int(user_id)))
        await db.commit()
        return int(cursor.rowcount or 0)


async def pending_removals(*, guild_id: int | None = None,
                           limit: int = 200, offset: int = 0) -> list[dict]:
    """A window over the pending removals, least-attempted first.

    Ordering by ``attempts`` keeps rows that keep failing from sitting at the
    head of the queue forever; ``id`` is the stable tie-breaker. ``offset`` lets
    the retry sweep rotate its window so even a block of rows that can never be
    attempted (a guild that is temporarily unreachable, a row waiting on its
    backoff) cannot hide the rest of the queue. The dashboard reads offset 0.
    """
    sql = ("SELECT id, guild_id, user_id, role_id, rule_id, attempts, "
           "last_error, updated_at FROM role_replacement_pending")
    params: list = []
    if guild_id is not None:
        sql += " WHERE guild_id=?"
        params.append(int(guild_id))
    sql += " ORDER BY attempts ASC, id ASC LIMIT ? OFFSET ?"
    params.extend([int(limit), int(offset)])
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(sql, params)
        rows = await cursor.fetchall()
    return [{"id": int(r[0]), "guild_id": int(r[1]), "user_id": int(r[2]),
             "role_id": int(r[3]), "rule_id": (int(r[4]) if r[4] is not None else None),
             "attempts": int(r[5] or 0), "last_error": r[6],
             "updated_at": r[7]} for r in rows]


async def pending_count(*, guild_id: int | None = None) -> int:
    """How many removals are still awaiting confirmation (rotation input)."""
    sql = "SELECT COUNT(*) FROM role_replacement_pending"
    params: list = []
    if guild_id is not None:
        sql += " WHERE guild_id=?"
        params.append(int(guild_id))
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(sql, params)
        row = await cursor.fetchone()
    return int(row[0] or 0)


async def pending_role_ids(guild_id: int, user_id: int) -> set[int]:
    """Role ids this member already has a durable retry obligation for.

    The pending row IS the obligation: it survives a restart and the retry
    sweep owns it (with the ``retry_delay`` backoff). The scan uses this set to
    skip work it has already recorded instead of re-attempting it every 15
    seconds - which is what stops one member's permanently unremovable
    conflicts from consuming the whole per-tick budget forever, and what makes
    the scan's forward progress independent of whether a removal can succeed.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT role_id FROM role_replacement_pending "
            "WHERE guild_id=? AND user_id=?", (int(guild_id), int(user_id)))
        return {int(row[0]) for row in await cursor.fetchall()}


def retry_delay(attempts: int) -> int:
    """Seconds owed before the next attempt after ``attempts`` failed attempts.

    Attempts 1 and 2 are due on the next sweep; from the third failure the wait
    is 10 minutes and doubles per further failure, capped at 6 hours. A
    permanently unmanageable removal is therefore still re-tested, just rarely
    enough that it cannot flood Discord — it is never discarded.
    """
    try:
        count = int(attempts or 0)
    except (TypeError, ValueError):
        return 0
    if count < 3:
        return 0
    step = min(count - 3, 16)  # 2**16 * 10min is far past the cap
    return min(RETRY_BASE_DELAY_SECONDS * (2 ** step), RETRY_MAX_DELAY_SECONDS)


def retry_due(row: dict, now: datetime | None = None) -> bool:
    """Is this pending row allowed to be attempted yet?

    A row whose ``updated_at`` cannot be parsed is treated as due: an
    unreadable timestamp must not postpone an obligation.
    """
    last = _parse_stored_time(row.get("updated_at"))
    if last is None:
        return True
    return (now or utcnow()) >= last + timedelta(
        seconds=retry_delay(row.get("attempts")))


# ── Removal ──────────────────────────────────────────────────────────────

async def _decide_removal(bot, guild_id: int, user_id: int, role_id: int,
                          member, *, rule_id: int | None,
                          keep_role_id: int | None) -> dict | None:
    """Terminal outcome for this removal, or None when it should go ahead.

    Every decision is made against ``member`` exactly as Discord reported it a
    moment ago, never against the event snapshot: the snapshot is a statement
    about the past, and an equip, a level claim or another listener may have
    changed the truth since. Both halves of the rule are checked - the
    conflicting role must still be held AND its keep role must still be held -
    so a stale event cannot strip a role the member is no longer meant to lose.
    """
    held = _role_ids(getattr(member, "roles", ()))
    if int(role_id) not in held:
        # Already gone (a duplicate event, or another system removed it).
        await _clear_pending(guild_id, user_id, role_id)
        return {"status": "already_absent", "role_id": int(role_id)}

    if keep_role_id is None:
        # The rule that justified this removal cannot be resolved. Nothing
        # justifies removing a role any more, so leave the member alone.
        await _clear_pending(guild_id, user_id, role_id)
        return {"status": "keep_absent", "role_id": int(role_id),
                "reason": "the rule no longer has a keep role"}
    if int(keep_role_id) not in held:
        await _clear_pending(guild_id, user_id, role_id)
        return {"status": "keep_absent", "role_id": int(role_id),
                "reason": f"the keep role {int(keep_role_id)} is no longer held"}

    try:
        reason = await role_removal_verdict(guild_id, user_id, role_id,
                                            bot=bot, member=member)
    except OwnershipUnavailable as exc:
        # Could not tell whether somebody else still owns this role. Never
        # remove on an unanswered question, and never drop the retry either:
        # the next sweep re-asks and may legitimately complete the removal.
        await _record_pending(guild_id, user_id, role_id,
                              rule_id=rule_id, error=exc.reason)
        return {"status": "unverified", "role_id": int(role_id),
                "reason": exc.reason}
    except Exception as exc:  # defensive: never treat a crash as permission
        reason = f"ownership could not be verified ({exc})"
        await _record_pending(guild_id, user_id, role_id,
                              rule_id=rule_id, error=reason)
        return {"status": "unverified", "role_id": int(role_id),
                "reason": reason}
    if reason:
        # Some other system still justifies this role. That is a decision, not
        # a failure: removal is not permitted, so no retry marker is kept.
        await _clear_pending(guild_id, user_id, role_id)
        return {"status": "kept", "role_id": int(role_id), "reason": reason}
    return None


async def _post_action_config_verdict(guild_id: int, *, token: str,
                                      rule_id: int | None,
                                      keep_role_id: int | None,
                                      role_id: int, user_id: int) -> str | None:
    """Did the configuration change while this action was in flight?

    The removal was already past its guard read, so it is the one action a
    concurrent configuration change could not stop. Re-reading the committed
    state right after it makes that bounded race visible in the log instead of
    silently assumed away; it cannot repeat, because the next guard read sees
    the new state.
    """
    try:
        return await _committed_config_verdict(
            guild_id, token=token, rule_id=rule_id,
            keep_role_id=keep_role_id, role_id=role_id)
    except Exception as exc:
        print(f"[ROLE REPLACEMENT] post-removal re-check failed for role "
              f"{role_id} / user {user_id} in {guild_id}: {exc}")
        return None


# One removal may be between its guard read and its ``remove_roles`` call per
# guild. The scan and the retry sweep are each already sequential, but event
# listeners run as independent tasks, so without this in-process gate two
# members of the same guild could both be authorized just before a
# configuration change and both complete after it. With it, at most ONE
# already-authorized action per guild can outlive the change.
#
# Deliberately an asyncio lock, not a database lock: it is held for a single
# Discord call, never across a batch, and the dashboard process is unaffected.
_GUILD_REMOVAL_GATES: dict[int, asyncio.Lock] = {}


def _guild_removal_gate(guild_id: int) -> asyncio.Lock:
    gid = int(guild_id)
    gate = _GUILD_REMOVAL_GATES.get(gid)
    if gate is None:
        gate = asyncio.Lock()
        _GUILD_REMOVAL_GATES[gid] = gate
    return gate


async def _remove_role_verified(bot, guild, user_id: int, role_id: int, *,
                                rule_id: int | None,
                                keep_role_id: int | None,
                                token: str | None = None) -> dict:
    """Remove one conflicting role, verified against authoritative state.

    The event snapshot is deliberately NOT trusted: Discord can redeliver an
    event, and another listener may have acted on the same update already. The
    member is fetched twice - once to decide, once to confirm - and a failed
    read is reported (and retried) instead of being read as success or absence.

    The decision is taken while holding the member's ``slot_lock``, the same
    lock every Inventory/Equip mutation takes, and against a member read *after*
    the lock was acquired. Without that, an equip could grant and record the
    role between the ownership check and the removal, and this feature would
    strip a role the member had just legitimately acquired.

    ``token`` is the rules fingerprint the caller's rule set was read under (the
    scan passes its batch token; the event path and the retry sweep pass None).
    Immediately before ``remove_roles`` the committed configuration is re-read
    from the database - see :func:`_committed_config_verdict` - so a dashboard
    change that already returned success in ANOTHER PROCESS stops this action
    instead of being overtaken by a stale in-memory rule set.
    """
    guild_id = int(guild.id)
    role = guild.get_role(int(role_id)) if hasattr(guild, "get_role") else None
    if role is None:
        # The configured role was deleted from the guild: there is nothing to
        # remove and no obligation could ever be satisfied. Drop any marker.
        await _clear_pending(guild_id, user_id, role_id)
        return {"status": "missing_role", "role_id": int(role_id)}

    # Guild-level geometry, not member state: safe to answer before the lock.
    from utils.permissions import check_bot_role_position
    can_remove, why = check_bot_role_position(guild, role)
    if not can_remove:
        await _record_pending(guild_id, user_id, role_id,
                              rule_id=rule_id, error=why)
        return {"status": "blocked", "role_id": int(role_id), "reason": why}

    from utils.equip_engine import slot_lock
    async with slot_lock(guild_id, user_id):
        current = await _fetch_member(guild, user_id)
        if current is MEMBER_ABSENT:
            await _clear_pending(guild_id, user_id, role_id)
            return {"status": "member_absent", "role_id": int(role_id)}
        if current is None:
            reason = "could not read the member's current roles"
            await _record_pending(guild_id, user_id, role_id,
                                  rule_id=rule_id, error=reason)
            return {"status": "unverified", "role_id": int(role_id),
                    "reason": reason}

        # Re-decide against what the member holds NOW, inside the lock, so the
        # ownership gate cannot be overtaken by an equip that already recorded
        # its entitlement.
        decided = await _decide_removal(bot, guild_id, user_id, role_id,
                                        current, rule_id=rule_id,
                                        keep_role_id=keep_role_id)
        if decided is not None:
            return decided

        # Authorization window: the committed configuration is re-read and the
        # removal is issued with NOTHING awaited in between except the guard
        # itself. The guild gate makes this a single in-flight window per guild,
        # so a configuration change cannot leave two authorized removals to
        # complete after it.
        async with _guild_removal_gate(guild_id):
            # Last gate before the irreversible call: the committed
            # configuration, read from the database (cross-process), not from
            # the rule set this batch was built from. Any mismatch means the
            # removal must not start.
            try:
                stale = await _committed_config_verdict(
                    guild_id, token=token, rule_id=rule_id,
                    keep_role_id=keep_role_id, role_id=role_id)
            except Exception as exc:
                reason = f"the configuration could not be re-verified ({exc})"
                await _record_pending(guild_id, user_id, role_id,
                                      rule_id=rule_id, error=reason)
                return {"status": "unverified", "role_id": int(role_id),
                        "reason": reason}
            if stale:
                # Not a failure and not a retry: the current configuration
                # simply does not ask for this removal any more, so any retry
                # marker it left behind is cancelled like a "kept" decision.
                # Re-creating the rule arms a fresh scan that re-attempts it
                # legitimately.
                await _clear_pending(guild_id, user_id, role_id)
                return {"status": "stale_config", "role_id": int(role_id),
                        "reason": stale}

            try:
                await current.remove_roles(
                    role, reason="Role replacement: conflicting role")
            except Exception as exc:
                await _record_pending(guild_id, user_id, role_id,
                                      rule_id=rule_id, error=str(exc))
                return {"status": "failed", "role_id": int(role_id),
                        "reason": str(exc)}

    # Confirmation happens outside the lock: nothing else should queue behind a
    # Discord round-trip just to read the result back.

    confirmed = await _fetch_member(guild, user_id)
    if confirmed is MEMBER_ABSENT:
        await _clear_pending(guild_id, user_id, role_id)
        return {"status": "removed", "role_id": int(role_id)}
    if confirmed is None:
        reason = "could not verify the role was removed"
        await _record_pending(guild_id, user_id, role_id,
                              rule_id=rule_id, error=reason)
        return {"status": "unverified", "role_id": int(role_id),
                "reason": reason}
    if int(role_id) in _role_ids(getattr(confirmed, "roles", ())):
        reason = "Discord still reports the role on the member"
        await _record_pending(guild_id, user_id, role_id,
                              rule_id=rule_id, error=reason)
        return {"status": "unconfirmed", "role_id": int(role_id),
                "reason": reason}
    await _clear_pending(guild_id, user_id, role_id)
    outcome = {"status": "removed", "role_id": int(role_id)}
    if token is not None:
        detected = await _post_action_config_verdict(
            guild_id, token=token, rule_id=rule_id,
            keep_role_id=keep_role_id, role_id=role_id, user_id=user_id)
        if detected:
            outcome["config_changed_during_removal"] = detected
    return outcome


# ── Event processing ─────────────────────────────────────────────────────

async def process_member_update(bot, before, after) -> dict:
    """Evaluate one role change against this guild's rules.

    Only ADDED roles are considered, so a removal (ours or anyone else's) can
    never trigger further rule processing. Returns a summary used for logging
    and by the regression tests.
    """
    result: dict = {"evaluated": False, "removed": [], "kept": [],
                    "blocked": [], "failed": [], "unconfirmed": [],
                    "events": [], "stale": False}
    guild = getattr(after, "guild", None)
    if guild is None or getattr(after, "bot", False):
        return result

    before_ids = _role_ids(getattr(before, "roles", ()))
    after_ids = _role_ids(getattr(after, "roles", ()))
    added = after_ids - before_ids
    if not added:
        return result

    rules = await load_enabled_rules(int(guild.id))
    if not rules["keep"] and not rules["conflict"]:
        return result
    result["evaluated"] = True

    # Which roles this update displaces.
    #
    # A role this feature is about to remove must never act as a keep role:
    # with A > B > D, adding B while A and D are held has to remove B and leave
    # D alone, because B is being displaced by A before its own rule could
    # apply. So displacement is settled FIRST - a role arriving as somebody
    # else's conflict loses its keep-role licence in the same pass - and only
    # the keep roles that survive that are allowed to displace anything.
    #
    # Every step is a set operation over the whole update, never a walk in id
    # order, so the outcome cannot depend on which role the loop happens to
    # visit first.
    targets: dict[int, dict] = {}
    while True:
        displaced = set(targets)

        # Keep roles that are still allowed to act, held and arrived alike.
        active = {role_id for role_id in after_ids
                  if role_id in rules["keep"] and role_id not in displaced}

        # 1. A conflicting role that just arrived is displaced by a keep role
        #    the member already holds - or one arriving with it.
        newly = set()
        for role_id in added:
            if role_id in displaced:
                continue
            for rule in rules["conflict"].get(role_id, ()):
                if rule["keep_role_id"] in active:
                    newly.add(role_id)
                    targets.setdefault(role_id, rule)
                    break

        # 2. Only now may a keep role act, and never if step 1 just displaced
        #    it. This is what stops B from removing D in the A > B > D chain.
        still_active = {role_id for role_id in active
                        if role_id not in displaced and role_id not in newly}
        for role_id in added:
            rule = rules["keep"].get(role_id)
            if not rule or role_id not in still_active:
                continue
            for conflict in rule["conflict_role_ids"]:
                if conflict in after_ids and conflict not in targets:
                    targets[conflict] = rule
                    newly.add(conflict)

        if not newly:
            break

    for role_id in sorted(targets):
        rule = targets[role_id]
        outcome = await _remove_role_verified(
            bot, guild, int(after.id), role_id, rule_id=rule.get("id"),
            keep_role_id=rule.get("keep_role_id"))
        result["events"].append(outcome)
        status = outcome["status"]
        if status == "stale_config":
            # The committed configuration no longer asks for anything this
            # event resolved. Stop: the remaining targets came from the same
            # now-superseded read.
            result["stale"] = True
            break
        if status == "removed":
            result["removed"].append(role_id)
        elif status == "kept":
            result["kept"].append(outcome)
        elif status == "blocked":
            result["blocked"].append(outcome)
        elif status in ("failed", "unverified", "unconfirmed"):
            result["failed"].append(outcome)
    return result


def describe(result: dict) -> list[str]:
    """Human-readable log lines for a :func:`process_member_update` result."""
    lines: list[str] = []
    for event in result.get("events") or ():
        status = event.get("status")
        role_id = event.get("role_id")
        if status == "removed":
            lines.append(f"[ROLE REPLACEMENT] Removed conflicting role "
                         f"{role_id} (verified absent).")
        elif status == "kept":
            lines.append(f"[ROLE REPLACEMENT] Kept role {role_id}: still "
                         f"{event.get('reason')}.")
        elif status == "keep_absent":
            lines.append(f"[ROLE REPLACEMENT] Kept role {role_id}: "
                         f"{event.get('reason')}.")
        elif status == "stale_config":
            lines.append(f"[ROLE REPLACEMENT] Stopped before removing role "
                         f"{role_id}: {event.get('reason')}.")
        elif status in ("blocked", "failed", "unverified", "unconfirmed"):
            lines.append(f"[ROLE REPLACEMENT] Could not remove role {role_id} "
                         f"({status}): {event.get('reason')}. Retry recorded.")
        if event.get("config_changed_during_removal"):
            # The one action a concurrent configuration change cannot stop: it
            # was already past its guard read. Reported, never silent.
            lines.append(f"[ROLE REPLACEMENT] Configuration changed while role "
                         f"{role_id} was being removed: "
                         f"{event['config_changed_during_removal']}.")
    return lines


def _compute_static_targets(held_ids: set[int], rules: dict[str, dict]) -> dict[int, dict]:
    """Resolve full standing rule displacement for ``held_ids`` on DAG ``rules``.

    Used for existing-member reconciliation and ``on_member_join`` (where there
    is no single ``added`` delta). Rules are guaranteed acyclic by
    :func:`validate_rule`. Processing keep roles in topological priority order
    ensures that in a chain ``A > B > D``:
      - if a member holds ``{A, B, D}``, ``A`` displaces ``B``, so ``B`` loses
        its keep-role status and ``D`` is NOT displaced;
      - if a member holds ``{B, D}`` (without ``A``), ``B`` survives and
        displaces ``D``.
    """
    keep_map = rules.get("keep") or {}
    if not keep_map or not held_ids:
        return {}

    held_keeps = {rid for rid in held_ids if rid in keep_map}
    if not held_keeps:
        return {}

    # Compute topological order among held keep roles: edge K1 -> K2 if K2 is in
    # K1's conflict_role_ids.
    in_degree = {k: 0 for k in held_keeps}
    outgoing: dict[int, list[int]] = {k: [] for k in held_keeps}
    for k in held_keeps:
        for cid in keep_map[k]["conflict_role_ids"]:
            if cid in held_keeps:
                outgoing[k].append(cid)
                in_degree[cid] += 1

    ready = sorted(k for k, deg in in_degree.items() if deg == 0)
    topo_order: list[int] = []
    while ready:
        node = ready.pop(0)
        topo_order.append(node)
        for child in sorted(outgoing[node]):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                ready.append(child)
                ready.sort()

    # Fallback if manually tampered DB had any residual nodes: deterministic sort
    for leftover in sorted(held_keeps - set(topo_order)):
        topo_order.append(leftover)

    targets: dict[int, dict] = {}
    for k in topo_order:
        if k in targets:
            # Displaced by a higher-priority keep role; loses keep-role licence.
            continue
        rule = keep_map[k]
        for cid in rule["conflict_role_ids"]:
            if cid in held_ids and cid not in targets:
                targets[cid] = rule
    return targets


# Outcomes that spend the per-tick budget: a removal was issued to Discord
# (removed / failed / unconfirmed) or a new retry obligation was written to
# ``role_replacement_pending`` (blocked / unverified). Everything else either
# writes nothing to Discord and creates no obligation (kept, already_absent,
# keep_absent, missing_role, member_absent) or is a decision to stop
# (stale_config), so charging it would only let non-actionable conflicts starve
# the removable ones behind them - and the members behind that.
_BUDGET_STATUSES = frozenset({"removed", "failed", "unconfirmed",
                              "unverified", "blocked"})


async def reconcile_member(bot, member, *, rules: dict[str, dict] | None = None,
                           token: str | None = None,
                           max_actions: int | None = None) -> dict:
    """Reconcile a single member (e.g. ``on_member_join`` or batch scan item)
    against all currently enabled rules for their guild.

    ``max_actions`` caps what this call may spend; the budget is charged only by
    outcomes that cost something outside this process - a Discord removal or a
    new retry obligation (see :data:`_BUDGET_STATUSES`). When the cap stops the
    member half-way, ``complete`` is False and the caller MUST NOT advance past
    the member.

    Progress is guaranteed even though the caller holds the cursor, because
    every target is handled in exactly one of four ways, and three of them are
    terminal for this member:

    * it is removed / has no obligation (``already_absent``, ``kept``, ...), so
      it is not a target next time;
    * it already has a pending row, which IS the durable obligation the retry
      sweep owns - it is deferred here (``deferred``) instead of re-attempted;
    * the attempt records a pending row and spends budget;
    * it is deferred to the next pass because the budget ran out.

    So each pass either finishes the member or moves its frontier forward: the
    non-actionable conflicts cannot pin the budget, and a conflict that cannot
    be removed is handed to the retry sweep once instead of being re-attempted
    forever. Without that, a member holding more conflicts than the per-tick
    budget - the first ones non-removable - would stop the whole guild's scan.

    Member reads are bounded too. ``_remove_role_verified`` takes one
    authoritative member read to decide and one to confirm, which is right for
    a single action but would mean one HTTP member-fetch PER CONFLICT for a
    member with many of them - and a "kept" decision never spends the removal
    budget, so nothing bounded it. So when a member has more than one conflict
    left to look at, this pass takes ONE read and uses it only to classify
    conflicts that need no removal (kept by ownership, already gone, keep role
    gone). A classification can only ever decline to act, so a stale answer is
    safe, and every "go" still runs the full verified path, which re-reads the
    member under ``slot_lock`` before it decides again. Member-fetch requests
    per member pass are therefore 1 + (2 per removal actually issued), not one
    per conflict.

    ``token`` is passed through to the per-action configuration guard. Returns
    ``actions`` (budget spent), ``deferred`` (obligations already recorded),
    ``complete`` and ``stale`` (the committed configuration stopped the work).
    """
    result: dict = {"evaluated": False, "removed": [], "kept": [],
                    "blocked": [], "failed": [], "unconfirmed": [],
                    "events": [], "actions": 0, "deferred": [],
                    "complete": True, "stale": False}
    guild = getattr(member, "guild", None)
    if guild is None or getattr(member, "bot", False):
        return result

    if rules is None:
        rules = await load_enabled_rules(int(guild.id))
    if not rules["keep"] and not rules["conflict"]:
        return result

    held_ids = _role_ids(getattr(member, "roles", ()))
    targets = _compute_static_targets(held_ids, rules)
    result["evaluated"] = True
    if not targets:
        return result

    guild_id = int(guild.id)
    user_id = int(member.id)
    durable = await pending_role_ids(guild_id, user_id)

    # One read for the whole pass, taken only when there is more than one live
    # conflict to classify: a single-target member is cheaper through the
    # verified path, which reads once anyway.
    shared = None
    actionable = [r for r in sorted(targets) if int(r) not in durable]
    if len(actionable) > 1:
        shared = await _fetch_member(guild, user_id)
        if shared is MEMBER_ABSENT:
            # The member left between the page and this pass: one read settles
            # every conflict instead of one member-fetch per conflict.
            await _clear_member_pending(guild_id, user_id)
            result["events"].append({"status": "member_absent",
                                     "role_id": int(actionable[0])})
            return result
        # shared is None => the read failed: fall through to the verified path,
        # which records "unverified" (and spends budget) instead of guessing.

    for role_id in sorted(targets):
        if max_actions is not None and result["actions"] >= int(max_actions):
            result["complete"] = False
            break
        if int(role_id) in durable:
            # Already recorded by an earlier attempt: the retry sweep owns it,
            # with its backoff. Re-attempting it here would only re-pay the same
            # cost every tick and - when the removal can never succeed - keep
            # the cursor pinned to this member forever.
            result["deferred"].append(int(role_id))
            continue
        rule = targets[role_id]
        outcome = None
        if shared is not None:
            # Classify against the one read. This can only ever conclude "no
            # removal", so it cannot act on a stale view; a "go" falls through
            # to the verified path below, which re-reads under the slot lock.
            outcome = await _decide_removal(
                bot, guild_id, user_id, role_id, shared,
                rule_id=rule.get("id"), keep_role_id=rule.get("keep_role_id"))
        if outcome is None:
            outcome = await _remove_role_verified(
                bot, guild, user_id, role_id, rule_id=rule.get("id"),
                keep_role_id=rule.get("keep_role_id"), token=token)
        if outcome.get("status") in _BUDGET_STATUSES:
            result["actions"] += 1
        result["events"].append(outcome)
        status = outcome["status"]
        if status == "stale_config":
            result["stale"] = True
            result["complete"] = False
            break
        if status == "removed":
            result["removed"].append(role_id)
        elif status == "kept":
            result["kept"].append(outcome)
        elif status == "blocked":
            result["blocked"].append(outcome)
        elif status in ("failed", "unverified", "unconfirmed"):
            result["failed"].append(outcome)
    return result


# ── Bounded, resumable guild reconciliation (bot-owned) ──────────────────

_GUILD_RECONCILE_LOCKS: dict[int, asyncio.Lock] = {}


def _guild_reconcile_lock(guild_id: int) -> asyncio.Lock:
    gid = int(guild_id)
    lock = _GUILD_RECONCILE_LOCKS.get(gid)
    if lock is None:
        lock = asyncio.Lock()
        _GUILD_RECONCILE_LOCKS[gid] = lock
    return lock


def _compile_rules_view(rules_list: list[dict]) -> dict[str, dict]:
    keep: dict[int, dict] = {}
    conflict: dict[int, list[dict]] = {}
    for rule in rules_list:
        if not rule.get("enabled"):
            continue
        view = {
            "id": int(rule["id"]),
            "keep_role_id": int(rule["keep_role_id"]),
            "conflict_role_ids": tuple(int(c) for c in rule["conflict_role_ids"]),
        }
        keep[view["keep_role_id"]] = view
        for role_id in view["conflict_role_ids"]:
            conflict.setdefault(role_id, []).append(view)
    return {"keep": keep, "conflict": conflict}


async def _fetch_member_batch(guild, after_user_id: int, batch_size: int) -> tuple[list, bool] | None:
    """Fetch up to ``batch_size`` guild members strictly after ``after_user_id``
    in ascending snowflake order.

    Prefers ``guild.fetch_members(limit=batch_size, after=discord.Object(id=...))``
    when supported by the guild object so uncached members in large servers are
    covered without loading the entire guild at once; falls back cleanly to
    sorted ``guild.members`` (e.g. unit-test doubles or cache-backed guilds).
    Returns ``(batch_members, exhausted)`` or ``None`` if member enumeration
    failed transiently (in which case the cursor MUST NOT advance).
    """
    limit = max(1, int(batch_size))
    after_id = int(after_user_id)

    fetch_members = getattr(guild, "fetch_members", None)
    if callable(fetch_members):
        after_arg = discord.Object(id=after_id) if after_id > 0 else None
        try:
            iterator = fetch_members(limit=limit, after=after_arg)
            batch = []
            async for m in iterator:
                batch.append(m)
            batch.sort(key=lambda m: int(m.id))
            exhausted = len(batch) < limit
            return batch, exhausted
        except Exception as exc:
            print(f"[ROLE REPLACEMENT] fetch_members failed in guild "
                  f"{getattr(guild, 'id', '?')} after={after_id}: {exc}")
            return None

    raw_members = getattr(guild, "members", None)
    if raw_members is None:
        return None
    items = list(raw_members.values()) if isinstance(raw_members, dict) else list(raw_members)
    eligible = sorted(
        (m for m in items if int(getattr(m, "id", 0)) > after_id),
        key=lambda m: int(m.id),
    )
    batch = eligible[:limit]
    exhausted = len(eligible) <= limit
    return batch, exhausted


async def reconcile_guild_batch(bot, guild, *,
                                batch_size: int = RECONCILE_BATCH_SIZE,
                                max_actions: int = RECONCILE_MAX_ACTIONS) -> dict:
    """Process at most one bounded page of existing members for ``guild``.

    Invariants:
    - Guarded by per-guild ``asyncio.Lock`` so two workers in the bot process
      can never scan the same guild concurrently.
    - Reads current enabled rules and computes ``rules_token``; if no enabled
      rules exist, marks state ``idle`` and exits.
    - If ``role_replacement_reconcile_state`` is missing or has an older
      ``rules_token``, resets ``next_after_user_id = 0`` and ``status = 'running'``
      before scanning.
    - If already ``completed`` for the current ``rules_token``, does nothing.
    - Evaluates up to ``batch_size`` members from ONE ``fetch_members`` page
      (one HTTP request for up to 1000 members, so the page size changes the
      request COUNT, not the payload volume) and spends at most ``max_actions``
      of the per-tick budget. The budget is charged only by a removal issued to
      Discord or by writing a new retry obligation - not by a conflict that is
      kept by ownership or otherwise needs no action - see
      :func:`reconcile_member`. With the 15-second loop that is ~250 members
      scanned and at most 25 removals / 25 new retry records per tick, per guild
      (~1,000 scanned, at most 100 removals and 100 retry records per minute),
      independent of each other.
    - Processes members strictly sequentially: no task per member, bounded
      memory, one write per tick. A crash or a cancellation therefore loses at
      most the page in flight (the cursor is persisted once per page); that
      page is simply re-evaluated, which is idempotent, never a second action.
    - The cursor only ever advances past a member that was FULLY processed. If
      the budget or a configuration change stops the page, the cursor stays on
      the last completed member, so the next tick re-evaluates the interrupted
      one and no remaining conflict is skipped.
    - That resumability cannot stall the scan: a member is only left incomplete
      by work that costs budget, and every target of that member is either
      removed, needs no action, or already has a pending row that the retry
      sweep owns (see :func:`reconcile_member`). Each pass therefore moves the
      member's frontier forward until it completes, even when its conflicts can
      never be removed.
    - Every failed/unconfirmed removal is durably recorded in
      ``role_replacement_pending`` inside ``_remove_role_verified`` BEFORE the
      cursor advances.
    - Before persisting cursor progress, re-verifies in ``BEGIN IMMEDIATE``
      that ``rules_token`` did NOT change while the batch was running. If an
      admin edited/toggled/deleted rules mid-batch, the stale batch's cursor is
      discarded and reset to ``0`` for the new token. Removals already made are
      not touched - the per-action guard in ``_remove_role_verified`` is what
      prevents a stale removal from STARTING after the change committed.
    """
    gid = int(guild.id)
    summary: dict = {
        "guild_id": gid,
        "ran": False,
        "status": "skipped",
        "scanned": 0,
        "removed": 0,
        "kept": 0,
        "failed": 0,
        "actions": 0,
        "deferred": 0,
        "config_changed_in_flight": 0,
        "next_after_user_id": 0,
    }
    lock = _guild_reconcile_lock(gid)
    if lock.locked():
        summary["status"] = "busy"
        return summary

    async with lock:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                rules_list = await _fetch_guild_rules_in_tx(db, gid)
                token = compute_rules_token(rules_list)
                now = _iso()
                cur = await db.execute(
                    "SELECT rules_token, next_after_user_id, status "
                    "FROM role_replacement_reconcile_state WHERE guild_id=?",
                    (gid,))
                state_row = await cur.fetchone()

                if not token:
                    if state_row is not None and (state_row[0] != "" or state_row[2] != "idle"):
                        await db.execute(
                            "UPDATE role_replacement_reconcile_state "
                            "SET rules_token='', next_after_user_id=0, status='idle', updated_at=? "
                            "WHERE guild_id=?",
                            (now, gid))
                    await db.commit()
                    summary["status"] = "idle"
                    return summary

                if state_row is None or str(state_row[0]) != token:
                    after_user_id = 0
                    await db.execute(
                        """
                        INSERT INTO role_replacement_reconcile_state
                            (guild_id, rules_token, next_after_user_id, status, updated_at)
                        VALUES (?, ?, 0, 'running', ?)
                        ON CONFLICT(guild_id) DO UPDATE SET
                            rules_token        = excluded.rules_token,
                            next_after_user_id = 0,
                            status             = 'running',
                            updated_at         = excluded.updated_at
                        """,
                        (gid, token, now))
                    await db.commit()
                else:
                    after_user_id = int(state_row[1])
                    current_status = str(state_row[2])
                    if current_status == "completed":
                        await db.commit()
                        summary["status"] = "completed"
                        summary["next_after_user_id"] = after_user_id
                        return summary
                    if current_status != "running":
                        await db.execute(
                            "UPDATE role_replacement_reconcile_state "
                            "SET status='running', updated_at=? WHERE guild_id=?",
                            (now, gid))
                    await db.commit()
            except BaseException:
                try:
                    await db.execute("ROLLBACK")
                except Exception:
                    pass
                raise

        fetched = await _fetch_member_batch(guild, after_user_id, batch_size)
        if fetched is None:
            summary["status"] = "fetch_failed"
            summary["next_after_user_id"] = after_user_id
            return summary

        batch, exhausted = fetched
        rules_view = _compile_rules_view(rules_list)
        summary["ran"] = True
        last_uid = after_user_id
        stopped_early = False

        for member in batch:
            uid = int(getattr(member, "id", 0))
            if getattr(member, "bot", False):
                # Bots are never touched by this feature, but they are still
                # fully processed members as far as the cursor is concerned.
                if uid > last_uid:
                    last_uid = uid
                continue
            budget = None
            if max_actions is not None:
                budget = max(0, int(max_actions) - int(summary["actions"]))
                if budget == 0:
                    # Budget spent: stop BEFORE touching this member, so the
                    # cursor stays on the last one that was fully processed.
                    stopped_early = True
                    break
            summary["scanned"] += 1
            res = await reconcile_member(bot, member, rules=rules_view,
                                         token=token, max_actions=budget)
            summary["actions"] += int(res.get("actions", 0))
            summary["deferred"] += len(res.get("deferred") or ())
            summary["removed"] += len(res["removed"])
            summary["kept"] += len(res["kept"])
            summary["failed"] += len(res["blocked"]) + len(res["failed"])
            if any(event.get("config_changed_during_removal")
                   for event in res.get("events") or ()):
                # The one action that was already past its guard read when the
                # configuration changed. Surfaced here so a batch run reports
                # it too, not only the event path.
                summary["config_changed_in_flight"] += 1
            if res.get("stale") or not res.get("complete", True):
                # This member is NOT fully processed: the cursor must stay on
                # the last member that was, so the next tick re-evaluates it.
                stopped_early = True
                break
            if uid > last_uid:
                last_uid = uid

        new_status = "running" if (stopped_early or not exhausted) else "completed"
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                latest_rules = await _fetch_guild_rules_in_tx(db, gid)
                latest_token = compute_rules_token(latest_rules)
                now = _iso()
                if not latest_token:
                    await db.execute(
                        """
                        INSERT INTO role_replacement_reconcile_state
                            (guild_id, rules_token, next_after_user_id, status, updated_at)
                        VALUES (?, '', 0, 'idle', ?)
                        ON CONFLICT(guild_id) DO UPDATE SET
                            rules_token='', next_after_user_id=0,
                            status='idle', updated_at=excluded.updated_at
                        """,
                        (gid, now))
                    await db.commit()
                    summary["status"] = "invalidated_idle"
                    summary["next_after_user_id"] = 0
                    return summary
                if latest_token != token:
                    # Rules changed mid-batch: invalidate cursor and restart from 0
                    # on the next tick under the new rules_token.
                    await db.execute(
                        """
                        INSERT INTO role_replacement_reconcile_state
                            (guild_id, rules_token, next_after_user_id, status, updated_at)
                        VALUES (?, ?, 0, 'pending', ?)
                        ON CONFLICT(guild_id) DO UPDATE SET
                            rules_token=excluded.rules_token,
                            next_after_user_id=0,
                            status='pending',
                            updated_at=excluded.updated_at
                        """,
                        (gid, latest_token, now))
                    await db.commit()
                    summary["status"] = "invalidated_restarted"
                    summary["next_after_user_id"] = 0
                    return summary

                await db.execute(
                    """
                    UPDATE role_replacement_reconcile_state
                    SET next_after_user_id=?, status=?, updated_at=?
                    WHERE guild_id=? AND rules_token=?
                    """,
                    (last_uid, new_status, now, gid, token))
                await db.commit()
            except BaseException:
                try:
                    await db.execute("ROLLBACK")
                except Exception:
                    pass
                raise

        summary["status"] = new_status
        summary["next_after_user_id"] = last_uid
        return summary


async def guilds_needing_reconcile() -> list[int]:
    """Guilds whose scan is not yet ``completed`` for their CURRENT rules.

    A read-only pre-check, so the 15-second loop does not open a write
    transaction for every guild with an enabled rule just to discover that its
    scan has been done for hours. ``reconcile_guild_batch`` still re-reads and
    re-checks the token authoritatively inside its own transaction; this only
    decides which guilds are worth entering.

    Uses the same fingerprint (:func:`compute_rules_token`) as the writer, so a
    guild whose rules changed while the bot was down is included here and gets
    its cursor reset by the batch itself.
    """
    rules_by_guild: dict[int, list[dict]] = {}
    states: dict[int, tuple[str, str]] = {}
    async with aiosqlite.connect(DB_PATH) as db:
        # One read transaction: the rules, the conflict links and the state must
        # be the SAME committed snapshot, or the fingerprint would be computed
        # from a mixture of two configurations.
        await db.execute("BEGIN")
        try:
            cursor = await db.execute(
                "SELECT guild_id, id, keep_role_id, enabled "
                "FROM role_replacement_rules ORDER BY id ASC")
            rule_rows = await cursor.fetchall()
            cursor = await db.execute(
                "SELECT rule_id, role_id FROM role_replacement_conflicts "
                "ORDER BY id ASC")
            conflict_rows = await cursor.fetchall()
            cursor = await db.execute(
                "SELECT guild_id, rules_token, status "
                "FROM role_replacement_reconcile_state")
            state_rows = await cursor.fetchall()
        finally:
            try:
                await db.execute("COMMIT")
            except Exception:
                pass

    conflicts_by_rule: dict[int, list[int]] = {}
    for rule_id, role_id in conflict_rows:
        conflicts_by_rule.setdefault(int(rule_id), []).append(int(role_id))
    for gid, rule_id, keep, enabled in rule_rows:
        rules_by_guild.setdefault(int(gid), []).append({
            "id": int(rule_id), "keep_role_id": int(keep),
            "enabled": bool(enabled),
            "conflict_role_ids": conflicts_by_rule.get(int(rule_id), []),
        })

    states.update({int(gid): (str(token or ""), str(status or ""))
                   for gid, token, status in state_rows})
    pending: list[int] = []
    for gid, rules in rules_by_guild.items():
        token = compute_rules_token(rules)
        if not token:
            continue  # no enabled rule: nothing to scan
        state = states.get(gid)
        if state is not None and state[0] == token and state[1] == "completed":
            continue
        pending.append(gid)
    return sorted(pending)


async def reconcile_pending_guilds(bot, *,
                                   batch_size: int = RECONCILE_BATCH_SIZE,
                                   max_actions: int = RECONCILE_MAX_ACTIONS) -> dict:
    """Advance bounded reconciliation by one page for every installed guild
    that has enabled rules not yet ``completed`` for their current ``rules_token``.

    The candidate list comes from the read-only pre-check, so completed guilds
    cost three SELECTs per tick instead of a write transaction.
    """
    totals = {"guilds_checked": 0, "batches_ran": 0, "removed": 0, "failed": 0,
              "deferred": 0, "config_changed_in_flight": 0}
    for gid in await guilds_needing_reconcile():
        guild = bot.get_guild(gid) if hasattr(bot, "get_guild") else None
        if guild is None:
            continue
        totals["guilds_checked"] += 1
        res = await reconcile_guild_batch(bot, guild, batch_size=batch_size,
                                          max_actions=max_actions)
        if res.get("ran"):
            totals["batches_ran"] += 1
            totals["removed"] += int(res.get("removed", 0))
            totals["failed"] += int(res.get("failed", 0))
            totals["deferred"] += int(res.get("deferred", 0))
            # Summed here so the sweep log can report the bounded in-flight
            # action (cogs/rolereplacement.py reads this key); before it was
            # only visible in the per-guild batch summary.
            totals["config_changed_in_flight"] += int(
                res.get("config_changed_in_flight", 0))
    return totals


async def rearm_completed_scans() -> dict:
    """Re-arm one fresh scan for every guild whose last pass completed.

    Called once per bot process, after READY. Two properties matter:

    * **An interrupted scan is never disturbed.** Only ``status='completed'``
      rows are re-armed; a ``pending``/``running`` row keeps
      ``next_after_user_id`` so it resumes exactly where it stopped. A bot
      restart mid-scan therefore costs the current page, not the scan.
    * **Role changes made while the bot was offline are reconciled.** Events
      missed during downtime are invisible to every listener; re-arming the
      completed scan for the SAME ``rules_token`` is what brings those members
      back into compliance.

    A guild with no enabled rule is left alone (it is ``idle`` by definition).
    The statement is a single bounded UPDATE, so calling it twice in a process
    is harmless: the first call flips the rows to ``pending`` and the second
    then matches nothing. The cog additionally calls it only once per process
    and skips it on reconnects.
    """
    now = _iso()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                """
                UPDATE role_replacement_reconcile_state
                SET status='pending', next_after_user_id=0, updated_at=?
                WHERE status='completed'
                  AND rules_token != ''
                  AND EXISTS (
                      SELECT 1 FROM role_replacement_rules r
                      WHERE r.guild_id = role_replacement_reconcile_state.guild_id
                        AND r.enabled = 1
                  )
                """,
                (now,))
            armed = int(cursor.rowcount or 0)
            await db.commit()
        except BaseException:
            try:
                await db.execute("ROLLBACK")
            except Exception:
                pass
            raise
    return {"rearmed": armed}


async def _guild_absence_is_authoritative(bot, guild_id: int) -> bool:
    """True only when Discord itself says the bot is no longer in this guild.

    A guild missing from ``bot.guilds`` is NOT proof: that cache is incomplete
    while the client connects and for guilds that arrive late, and clearing a
    pending row destroys a real obligation.

    Absence counts as established only on ``discord.NotFound`` (HTTP 404
    "Unknown Guild") from ``fetch_guild``: the guild no longer exists for this
    bot, so no removal there can ever be performed. Everything else keeps the
    obligation - ``discord.Forbidden`` (HTTP 403 "Missing Access"), which is
    also returned for access/permission failures while the bot is still a
    member, plus not-ready, still-listed, rate limit, timeout, 5xx, or an object
    without the method.
    """
    try:
        is_ready = getattr(bot, "is_ready", None)
        if callable(is_ready) and not is_ready():
            return False
        get_guild = getattr(bot, "get_guild", None)
        if callable(get_guild) and get_guild(int(guild_id)) is not None:
            return False
    except Exception:
        return False

    fetch_guild = getattr(bot, "fetch_guild", None)
    if not callable(fetch_guild):
        return False
    try:
        await fetch_guild(int(guild_id))
        return False  # reachable: the obligation is still ours
    except discord.NotFound:
        # GET /guilds/{id} answered 404 "Unknown Guild": the guild does not
        # exist for this bot any more. That is the only unambiguous answer.
        return True
    except discord.Forbidden:
        # 403 "Missing Access" is ambiguous: for a guild the bot has left it
        # usually means the same thing, but the same status is returned for an
        # access/permission failure while the bot IS still a member (access
        # being revoked, a shard that has not caught up, a guild outage). It
        # therefore proves nothing, and the obligation is retained.
        return False
    except Exception:
        return False


async def _retry_justification(guild_id: int, row: dict) -> tuple[str, int | None]:
    """Is the pending removal still what the CURRENT configuration asks for?

    A pending row is a reminder of an intention, not a standing order: the
    administrator may have disabled the rule, deleted it, or edited the
    conflicting role away since it was written - and the dashboard promises
    that deleting a rule leaves members' roles alone. A row that names no rule,
    or a rule that no longer exists, is treated conservatively: with nothing to
    justify it, the member keeps the role.

    Returns ``(verdict, keep_role_id)`` where verdict is one of ``apply``,
    ``not_configured`` or ``unknown`` (a read that failed: keep waiting, never
    remove on a guess).
    """
    rule_id = row.get("rule_id")
    if rule_id is None:
        return "not_configured", None
    try:
        rule = await get_rule(guild_id, int(rule_id))
    except Exception as exc:
        print(f"[ROLE REPLACEMENT] rule lookup failed for rule {rule_id} "
              f"in guild {guild_id}: {exc}")
        return "unknown", None
    if rule is None:
        return "not_configured", None
    if not rule.get("enabled"):
        return "not_configured", None
    if int(row["role_id"]) not in {int(r) for r in rule["conflict_role_ids"]}:
        return "not_configured", None
    return "apply", int(rule["keep_role_id"])


async def retry_pending(bot, *, limit: int = 200) -> dict:
    """Retry removals Discord never confirmed.

    A row is deleted only once the role is proven gone, the member left, the
    configured role no longer exists, the current configuration no longer asks
    for the removal, another system now justifies the role, or Discord
    authoritatively reports the bot is no longer in that guild.

    Fairness and pacing, both on the existing columns:

    * the window is ordered ``attempts ASC, id ASC`` and rotates by ``limit``
      per sweep (:data:`_RETRY_WINDOW_OFFSET`). A block of rows that can never
      be attempted - a guild that is temporarily unreachable, rows serving a
      backoff - therefore cannot hide the rest of the queue the way a plain
      ``ORDER BY id LIMIT n`` head does. Every row is visited within
      ``ceil(pending / limit)`` sweeps.
    * a row is skipped until ``updated_at + retry_delay(attempts)`` has passed
      (:func:`retry_due`), so a permanently blocked removal is re-tested on a
      doubling schedule capped at 6 hours instead of every 10 minutes. It is
      never discarded: only a configuration change, a confirmed/moot removal,
      or authoritative guild absence retires a row.
    """
    global _RETRY_WINDOW_OFFSET
    summary = {"checked": 0, "removed": 0, "cleared": 0, "pending": 0,
               "waiting": 0, "retired": 0}
    total = await pending_count()
    offset = _RETRY_WINDOW_OFFSET if total > int(limit) else 0
    if offset >= max(total, 1):
        offset = 0
    rows = await pending_removals(limit=limit, offset=offset)
    # Advance the window whatever this sweep finds, so the next sweep starts
    # where this one stopped even if every row in it was skipped.
    _RETRY_WINDOW_OFFSET = 0 if total <= int(limit) else (offset + int(limit)) % total

    for row in rows:
        summary["checked"] += 1
        if not retry_due(row):
            summary["waiting"] += 1
            continue
        guild = bot.get_guild(row["guild_id"]) if hasattr(bot, "get_guild") else None
        if guild is None:
            # Absence is only acted on when Discord itself confirms it; a guild
            # that is merely unreachable keeps its obligation.
            if await _guild_absence_is_authoritative(bot, row["guild_id"]):
                await _clear_pending(row["guild_id"], row["user_id"], row["role_id"])
                summary["retired"] += 1
            else:
                summary["pending"] += 1
            continue
        verdict, keep_role_id = await _retry_justification(row["guild_id"], row)
        if verdict == "not_configured":
            # Disabled / deleted / edited away: the dashboard's promise that
            # retiring a rule strands nobody takes precedence.
            await _clear_pending(row["guild_id"], row["user_id"], row["role_id"])
            summary["cleared"] += 1
            continue
        if verdict == "unknown":
            summary["pending"] += 1
            continue
        try:
            outcome = await _remove_role_verified(
                bot, guild, row["user_id"], row["role_id"],
                rule_id=row["rule_id"], keep_role_id=keep_role_id)
        except Exception as exc:
            print(f"[ROLE REPLACEMENT] retry failed for role {row['role_id']} "
                  f"/ user {row['user_id']} in {row['guild_id']}: {exc}")
            summary["pending"] += 1
            continue
        status = outcome.get("status")
        if status == "removed":
            summary["removed"] += 1
        elif status in ("already_absent", "member_absent", "missing_role",
                        "kept", "keep_absent", "stale_config"):
            summary["cleared"] += 1
        else:
            summary["pending"] += 1
            print(f"[ROLE REPLACEMENT] still pending for role {row['role_id']} "
                  f"/ user {row['user_id']} in {row['guild_id']}: "
                  f"{outcome.get('reason')}")
    return summary
