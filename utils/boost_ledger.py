"""Best-effort event-driven Boost Ledger for Booster Level 2 (`boost2_role_id`).

Discord API Context & Explicit Limitations
------------------------------------------
1. ``discord.Member`` exposes ONLY ``premium_since`` (the UTC timestamp when the
   member's current continuous boost session started) and does NOT expose a
   per-member boost count. ``discord.Guild.premium_subscription_count`` is the
   server-wide aggregate and MUST NEVER be used as an individual member count.
2. Discord's internal ``GET /guilds/{guild.id}/premium/subscriptions`` endpoint
   is restricted to user accounts (error ``20001`` for bots).
3. When a guild configures a System Messages Channel and enables boost system
   notifications, Discord posts a system message with ``MessageType`` in
   ``{8, 9, 10, 11}`` (`premium_guild_subscription`, `premium_guild_tier_1..3`),
   ``message.author`` set to the boosting member, and ``message.content`` set
   to ``""`` (for 1 boost in that action) or ``"<N>"`` (when ``<N>`` boosts are
   applied together).
4. Discord NEVER emits a system message or ``Member`` field update when a
   member drops from 2 boosts to 1 boost (`2 -> 1` partial downgrade) while
   keeping at least one boost active. Therefore:
   - Automatic ``2 -> 1`` downgrade detection from live Discord events is NOT
     possible and is NEVER claimed.
   - Booster Level 2 is granted ONLY when positive evidence in
     ``member_boost_events`` (or an explicit per-member test wrapper) confirms
     at least 2 boosts within the member's CURRENT continuous ``premium_since``
     session.
   - Booster Level 2 is NOT stripped merely because historical messages are
     missing, deleted, or inaccessible (`count_known = False`).
   - On full unboost (`premium_since -> None`), the member's prior-session
     ledger rows are cleared and unowned booster roles are retired through the
     existing `slot_lock` + `role_removal_blocked` protections.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import aiosqlite
import discord

from database import DB_PATH
from utils.formatters import now_iso

BOOST_SYSTEM_MESSAGE_TYPES = frozenset({
    discord.MessageType.premium_guild_subscription,
    discord.MessageType.premium_guild_tier_1,
    discord.MessageType.premium_guild_tier_2,
    discord.MessageType.premium_guild_tier_3,
})
BOOST_SYSTEM_RAW_TYPE_VALUES = frozenset({8, 9, 10, 11})

SCAN_BATCH_SIZE = 100
MAX_BOOTSTRAP_PAGES_PER_TICK = 3
MAX_INCREMENTAL_PAGES_PER_TICK = 3
INTER_PAGE_DELAY_SECONDS = 0.25

# Discord permission bitflags (used by both bot objects and dashboard REST JSON)
VIEW_CHANNEL_PERM = 1 << 10          # 0x400
READ_MESSAGE_HISTORY_PERM = 1 << 16  # 0x10000
ADMINISTRATOR_PERM = 1 << 3          # 0x8
SUPPRESS_PREMIUM_SUBSCRIPTIONS_FLAG = 1 << 1  # SystemChannelFlags raw bit 2

_MEMBER_LEDGER_SQL = """
    CREATE TABLE IF NOT EXISTS member_boost_events (
        guild_id              INTEGER NOT NULL,
        user_id               INTEGER NOT NULL,
        message_id            INTEGER NOT NULL,
        boost_delta           INTEGER NOT NULL,
        session_premium_since TEXT NOT NULL,
        created_at            TEXT NOT NULL,
        UNIQUE (guild_id, message_id)
    )
"""

_SCAN_STATE_SQL = """
    CREATE TABLE IF NOT EXISTS member_boost_scan_state (
        guild_id                INTEGER PRIMARY KEY,
        channel_id              INTEGER,
        last_scanned_message_id INTEGER,
        status                  TEXT NOT NULL DEFAULT 'idle',
        updated_at              TEXT NOT NULL
    )
"""

_GUILD_SCAN_LOCKS: dict[int, asyncio.Lock] = {}


def _guild_scan_lock(guild_id: int) -> asyncio.Lock:
    lock = _GUILD_SCAN_LOCKS.get(int(guild_id))
    if lock is None:
        lock = asyncio.Lock()
        _GUILD_SCAN_LOCKS[int(guild_id)] = lock
    return lock


async def ensure_boost_ledger_tables(db: aiosqlite.Connection | None = None) -> None:
    """Idempotently ensure the two authorized additive tables exist."""
    if db is not None:
        await db.execute(_MEMBER_LEDGER_SQL)
        await db.execute(_SCAN_STATE_SQL)
        return
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(_MEMBER_LEDGER_SQL)
        await conn.execute(_SCAN_STATE_SQL)
        await conn.commit()


def parse_iso_utc(raw: Any) -> datetime | None:
    """Normalize a `datetime` or ISO-8601 string to an aware UTC `datetime`."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str):
        txt = raw.strip()
        if not txt:
            return None
        if txt.endswith("Z"):
            txt = txt[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(txt)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def normalize_premium_since(raw: Any) -> str | None:
    """Canonical UTC ISO-8601 string (second/microsecond-stable) for `premium_since`."""
    dt = parse_iso_utc(raw)
    if dt is None:
        return None
    return dt.isoformat()


def is_boost_system_message(message: Any) -> bool:
    """True only for Discord boost system messages (`MessageType` 8..11)."""
    msg_type = getattr(message, "type", None)
    if msg_type in BOOST_SYSTEM_MESSAGE_TYPES:
        return True
    raw_val = getattr(msg_type, "value", msg_type)
    try:
        return int(raw_val) in BOOST_SYSTEM_RAW_TYPE_VALUES
    except (TypeError, ValueError):
        return False


def parse_boost_message_delta(message: Any) -> int:
    """Extract the positive boost count applied by a Discord boost system message.

    In Discord's API (`discord/message.py` `Message.system_content`), single-boost
    system messages carry `content == ""`, while multi-boost batches carry the
    positive integer count in `content` (e.g. `"2"` -> `"... boosted the server 2 times!"`).
    Malformed or non-positive content safely falls back to `1` (never `0` or negative,
    and never reading `Guild.premium_subscription_count`).
    """
    raw_content = getattr(message, "content", None)
    if isinstance(raw_content, str):
        stripped = raw_content.strip()
        if stripped.isascii() and stripped.isdigit():
            val = int(stripped)
            if val >= 1:
                return val
    return 1


def snowflake_to_utc(snowflake_id: int) -> datetime:
    """Convert a Discord snowflake ID into its UTC creation timestamp."""
    discord_epoch_ms = 1420070400000
    ts_ms = (int(snowflake_id) >> 22) + discord_epoch_ms
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)


def message_belongs_to_session(
    message_created_at: datetime | None,
    message_id: int,
    session_premium_since: Any,
    *,
    clock_skew_seconds: float = 120.0,
) -> bool:
    """True when the boost system message occurred within the member's current
    continuous boost session (`premium_since`).

    Allows a small negative skew window (`120s`) because Discord generates the
    system message and updates `premium_since` asynchronously within milliseconds
    to a few seconds of each other.
    """
    session_dt = parse_iso_utc(session_premium_since)
    if session_dt is None:
        return False
    msg_dt = parse_iso_utc(message_created_at) or snowflake_to_utc(int(message_id))
    return (msg_dt - session_dt).total_seconds() >= -abs(float(clock_skew_seconds))


async def clear_member_boost_session(
    guild_id: int,
    user_id: int,
    *,
    keep_session_premium_since: str | None = None,
    ended_session: str | None = None,
    db: aiosqlite.Connection | None = None,
) -> int:
    """Delete ledger rows for `(guild_id, user_id)` when a boost session ends
    (or prune rows from superseded sessions when `keep_session_premium_since` is given).
    """
    async def _run(conn: aiosqlite.Connection) -> int:
        await ensure_boost_ledger_tables(conn)
        if ended_session:
            cur = await conn.execute(
                "DELETE FROM member_boost_events "
                "WHERE guild_id = ? AND user_id = ? AND session_premium_since = ?",
                (int(guild_id), int(user_id), ended_session),
            )
        elif keep_session_premium_since:
            cur = await conn.execute(
                "DELETE FROM member_boost_events "
                "WHERE guild_id = ? AND user_id = ? AND session_premium_since < ?",
                (int(guild_id), int(user_id), str(keep_session_premium_since)),
            )
        else:
            cur = await conn.execute(
                "DELETE FROM member_boost_events WHERE guild_id = ? AND user_id = ?",
                (int(guild_id), int(user_id)),
            )
        return int(cur.rowcount or 0)

    if db is not None:
        return await _run(db)
    async with aiosqlite.connect(DB_PATH) as conn:
        deleted = await _run(conn)
        await conn.commit()
        return deleted


def _session_floor(session):
    # Snowflakes have millisecond precision, premium_since may be finer.
    since = parse_iso_utc(session)
    return since.replace(microsecond=since.microsecond // 1000 * 1000)


async def _session_totals(db, guild_id, user_id, session):
    # Older imports accepted messages in the pre-session scan lookback.
    # Preserve those rows without treating them as verified tier evidence.
    return await (await db.execute(
        "SELECT COALESCE(SUM(boost_delta), 0), COUNT(*) FROM member_boost_events "
        "WHERE guild_id=? AND user_id=? AND session_premium_since=? "
        "AND boost_delta>0 AND julianday(created_at)>=julianday(?)",
        (int(guild_id), int(user_id), session, _session_floor(session).isoformat()),
    )).fetchone()


async def get_session_boost_count(
    guild_id: int,
    user_id: int,
    current_premium_since: Any,
    *,
    db: aiosqlite.Connection | None = None,
) -> tuple[int, bool]:
    """Return `(effective_boost_level, evidence_confirmed)` for a member's
    current continuous boost session using persisted ledger events.

    - If `current_premium_since` is falsy: returns `(0, True)`.
    - Sums `boost_delta` ONLY for rows matching `(guild_id, user_id)` AND
      `session_premium_since == normalize_premium_since(current_premium_since)`.
    - If matching events exist with sum >= 2: returns `(sum, True)` (positive
      evidence of 2+ boosts in the current session).
    - If matching events exist with sum == 1: returns `(1, False)` — 1 boost
      is observed, while any potential unobserved prior/deleted message remains
      conservatively unknown (`count_known=False`) so existing safe behavior is
      preserved, and Level 2 is NOT granted because positive >=2 evidence does
      not exist.
    - If zero matching events exist (historical messages unavailable, deleted,
      or predating tracking): returns `(1, False)` — count is marked unknown,
      never invented.
    """
    norm_session = normalize_premium_since(current_premium_since)
    if not norm_session:
        return 0, True

    async def _query(conn: aiosqlite.Connection) -> tuple[int, int]:
        await ensure_boost_ledger_tables(conn)
        return await _session_totals(conn, guild_id, user_id, norm_session)

    if db is not None:
        total_delta, event_rows = await _query(db)
    else:
        async with aiosqlite.connect(DB_PATH) as conn:
            total_delta, event_rows = await _query(conn)

    if event_rows <= 0:
        return 1, False
    level = max(1, int(total_delta))
    # Because Discord never emits partial 2 -> 1 downgrade events, count_known
    # is True for >=2 positive-grant eligibility, while 1-boost ledger state
    # never claims authority to strip an admin-held role (`False`).
    return level, bool(level >= 2)


async def resolve_effective_booster_level(
    guild_id: int,
    user_id: int,
    *,
    member: Any = None,
    bot: Any = None,
    db: aiosqlite.Connection | None = None,
) -> tuple[int, bool]:
    """Unified async resolver combining `discord.Member` / test-wrapper state
    with `member_boost_events` session evidence.

    1. Non-boosting (`member is None` or `not member.premium_since`) -> `(0, True)`.
    2. Explicit per-member `premium_subscription_count` wrapper (`count_known=True`
       from `_booster_level_for`) -> `(wrapper_level, True)` (preserves existing
       unit/lifecycle harnesses).
    3. Real `discord.Member` (`count_known=False` on `Member` alone) -> queries
       `get_session_boost_count(guild_id, user_id, member.premium_since)`.
    """
    from utils.timed_ownership import _booster_level_for, _resolve_member_from_bot

    resolved_member = _resolve_member_from_bot(bot, int(guild_id), int(user_id), member)
    base_level, base_known = _booster_level_for(resolved_member)
    if base_level < 1:
        return 0, True
    if base_known:
        return base_level, True
    ledger_level, ledger_confirmed = await get_session_boost_count(
        int(guild_id),
        int(user_id),
        getattr(resolved_member, "premium_since", None),
        db=db,
    )
    return max(base_level, ledger_level), ledger_confirmed


async def _resolve_live_booster_member(
    guild: Any,
    user_id: int,
    fallback_author: Any = None,
    *,
    allow_http_fetch: bool = True,
) -> Any:
    """Resolve the guild `Member` for `user_id` so `premium_since` can be read."""
    member = guild.get_member(int(user_id)) if hasattr(guild, "get_member") else None
    if member is not None:
        # A stale message author cannot reverse a cached full unboost.
        return member
    if (
        fallback_author is not None
        and getattr(fallback_author, "id", None) == int(user_id)
        and getattr(fallback_author, "premium_since", None) is not None
    ):
        return fallback_author
    if allow_http_fetch and hasattr(guild, "fetch_member"):
        try:
            fetched = await guild.fetch_member(int(user_id))
            if fetched is not None:
                return fetched
        except Exception:
            pass
    return member or fallback_author


async def record_boost_system_message(
    guild: Any,
    message: Any,
    *,
    member: Any = None,
    allow_member_fetch: bool = True,
    live_event: bool = False,
) -> dict[str, Any]:
    """Idempotently process a single boost system message (used identically for
    live `on_message` events and historical channel backfill).

    Returns a structured dict:
        ``{"recorded": bool, "duplicate": bool, "skipped_reason": str|None,
           "user_id": int|None, "boost_delta": int, "session_count": int,
           "session_premium_since": str|None}``
    """
    if guild is None or not is_boost_system_message(message):
        return {
            "recorded": False,
            "duplicate": False,
            "skipped_reason": "not_boost_system_message",
            "user_id": None,
            "boost_delta": 0,
            "session_count": 0,
            "session_premium_since": None,
        }

    author = getattr(message, "author", None)
    raw_uid = getattr(author, "id", None)
    raw_mid = getattr(message, "id", None)
    if raw_uid is None or raw_mid is None:
        return {
            "recorded": False,
            "duplicate": False,
            "skipped_reason": "missing_author_or_message_id",
            "user_id": None,
            "boost_delta": 0,
            "session_count": 0,
            "session_premium_since": None,
        }

    guild_id = int(guild.id)
    user_id = int(raw_uid)
    message_id = int(raw_mid)
    delta = parse_boost_message_delta(message)

    target_member = member or await _resolve_live_booster_member(
        guild, user_id, author, allow_http_fetch=allow_member_fetch
    )
    raw_premium_since = getattr(target_member, "premium_since", None) if target_member is not None else None
    norm_session = normalize_premium_since(raw_premium_since)
    if not norm_session:
        # Member is not currently boosting (already unboosted or left). Never
        # fabricate an active session for an ended boost.
        return {
            "recorded": False,
            "duplicate": False,
            "skipped_reason": "member_not_currently_boosting",
            "user_id": user_id,
            "boost_delta": delta,
            "session_count": 0,
            "session_premium_since": None,
        }

    msg_created_at = getattr(message, "created_at", None)
    author_session = normalize_premium_since(getattr(author, "premium_since", None))
    # discord.py may resolve even a *historical* author to the current
    # Member. Keep the scan lookback, but don't credit ambiguous messages
    # preceding this session. Snowflakes have millisecond precision.
    earliest = _session_floor(norm_session)
    if ((author_session and author_session != norm_session)
            or not message_belongs_to_session(msg_created_at, message_id, earliest,
                                               clock_skew_seconds=0)):
        return {
            "recorded": False,
            "duplicate": False,
            "skipped_reason": "predates_current_boost_session",
            "user_id": user_id,
            "boost_delta": delta,
            "session_count": 0,
            "session_premium_since": norm_session,
        }

    created_iso = (
        parse_iso_utc(msg_created_at).isoformat()
        if parse_iso_utc(msg_created_at) is not None
        else snowflake_to_utc(message_id).isoformat()
    )

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        await ensure_boost_ledger_tables(db)
        current = guild.get_member(user_id) if hasattr(guild, "get_member") else None
        if current is not None and normalize_premium_since(current.premium_since) != norm_session:
            return {"recorded": False, "duplicate": False, "skipped_reason": "session_changed",
                    "user_id": user_id, "boost_delta": delta, "session_count": 0,
                    "session_premium_since": None}
        # Clean up any leftover rows from an older `premium_since` session for
        # this member so only the current continuous session is retained.
        await db.execute(
            "DELETE FROM member_boost_events "
            "WHERE guild_id = ? AND user_id = ? AND session_premium_since < ?",
            (guild_id, user_id, norm_session),
        )
        cur = await db.execute(
            """
            INSERT OR IGNORE INTO member_boost_events
                (guild_id, user_id, message_id, boost_delta, session_premium_since, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (guild_id, user_id, message_id, int(delta), norm_session, created_iso),
        )
        inserted = int(cur.rowcount or 0) > 0
        session_total, _ = await _session_totals(db, guild_id, user_id, norm_session)
        if inserted and live_event:
            # Persist the actual eligibility edge with the evidence. A crash
            # before the HTTP request leaves known-pending work, not an
            # undocumented absence. Never bootstrap from a replayed message.
            from utils.boost_roles import observe
            earned = {n for n in (1, 2) if session_total - delta < n <= session_total}
            if (parse_iso_utc(created_iso) - parse_iso_utc(norm_session)).total_seconds() > 120:
                earned.discard(1)  # a later boost doesn't re-earn the first reward
            await observe(db, guild, user_id, norm_session, earned=earned)
        await db.commit()

    return {
        "recorded": inserted,
        "duplicate": not inserted,
        "skipped_reason": None,
        "user_id": user_id,
        "boost_delta": int(delta),
        "session_count": session_total,
        "session_premium_since": norm_session,
    }


def evaluate_bot_guild_boost_collection_health(guild: Any) -> dict[str, Any]:
    """Inspect a live `discord.Guild` object in the bot process and report
    whether Discord boost system messages can be collected reliably.
    """
    warnings: list[str] = []
    if guild is None:
        return {
            "healthy": False,
            "status": "guild_unavailable",
            "system_channel_id": None,
            "boost_messages_enabled": False,
            "can_view_channel": False,
            "can_read_history": False,
            "warnings": ["Guild is unavailable."],
        }

    # Check system channel flags (`premium_subscriptions` property is True when
    # boost notifications are ENABLED in discord.py).
    boost_msgs_enabled = True
    sys_flags = getattr(guild, "system_channel_flags", None)
    if sys_flags is not None:
        if hasattr(sys_flags, "premium_subscriptions"):
            boost_msgs_enabled = bool(sys_flags.premium_subscriptions)
        elif isinstance(sys_flags, int):
            boost_msgs_enabled = not bool(sys_flags & SUPPRESS_PREMIUM_SUBSCRIPTIONS_FLAG)

    raw_sys_cid = getattr(guild, "system_channel_id", None)
    sys_channel = getattr(guild, "system_channel", None)
    if sys_channel is None and raw_sys_cid and hasattr(guild, "get_channel"):
        try:
            sys_channel = guild.get_channel(int(raw_sys_cid))
        except (TypeError, ValueError):
            sys_channel = None
    if raw_sys_cid is None and sys_channel is not None:
        raw_sys_cid = getattr(sys_channel, "id", None)

    if not raw_sys_cid:
        warnings.append(
            "No Discord System Messages Channel is set in Server Settings -> Engagement. "
            "Discord will not post boost system messages, so 2nd boosts cannot be detected automatically."
        )
    if not boost_msgs_enabled:
        warnings.append(
            "'Send a message when someone boosts this server' is disabled in Server Settings -> Engagement. "
            "Enable it so Nero can observe 2nd boosts."
        )

    can_view = False
    can_history = False
    if raw_sys_cid:
        if sys_channel is None:
            warnings.append(
                f"System Messages Channel ({raw_sys_cid}) is inaccessible or missing from cache; "
                "grant Nero View Channel and Read Message History permissions."
            )
        else:
            me = getattr(guild, "me", None)
            perms = (
                sys_channel.permissions_for(me)
                if (me is not None and hasattr(sys_channel, "permissions_for"))
                else None
            )
            if perms is None:
                # Lightweight test doubles without permissions_for default to accessible
                # unless explicitly restricted.
                can_view = True
                can_history = True
            else:
                is_admin = bool(getattr(perms, "administrator", False))
                can_view = is_admin or bool(getattr(perms, "view_channel", False))
                can_history = is_admin or bool(getattr(perms, "read_message_history", False))
                if not can_view:
                    warnings.append(
                        f"Nero lacks 'View Channel' permission in System Messages Channel #{getattr(sys_channel, 'name', raw_sys_cid)}."
                    )
                elif not can_history:
                    warnings.append(
                        f"Nero lacks 'Read Message History' permission in System Messages Channel #{getattr(sys_channel, 'name', raw_sys_cid)} "
                        "(restart/history backfill for 2nd boosts will be unavailable)."
                    )

    healthy = bool(raw_sys_cid and boost_msgs_enabled and can_view and can_history)
    if not raw_sys_cid:
        status = "missing_system_channel"
    elif not boost_msgs_enabled:
        status = "boost_notifications_disabled"
    elif not can_view:
        status = "missing_view_channel"
    elif not can_history:
        status = "missing_read_history"
    else:
        status = "ok"

    return {
        "healthy": healthy,
        "status": status,
        "system_channel_id": int(raw_sys_cid) if raw_sys_cid else None,
        "boost_messages_enabled": boost_msgs_enabled,
        "can_view_channel": can_view,
        "can_read_history": can_history,
        "warnings": warnings,
    }


async def get_scan_state(guild_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(DB_PATH) as db:
        await ensure_boost_ledger_tables(db)
        cur = await db.execute(
            "SELECT guild_id, channel_id, last_scanned_message_id, status, updated_at "
            "FROM member_boost_scan_state WHERE guild_id = ?",
            (int(guild_id),),
        )
        row = await cur.fetchone()
        if not row:
            return None
        return {
            "guild_id": int(row[0]),
            "channel_id": int(row[1]) if row[1] is not None else None,
            "last_scanned_message_id": int(row[2]) if row[2] is not None else None,
            "status": str(row[3]),
            "updated_at": str(row[4]),
        }


async def _upsert_scan_state(
    guild_id: int,
    channel_id: int | None,
    last_scanned_message_id: int | None,
    status: str,
) -> None:
    now = now_iso()
    async with aiosqlite.connect(DB_PATH) as db:
        await ensure_boost_ledger_tables(db)
        await db.execute(
            """
            INSERT INTO member_boost_scan_state
                (guild_id, channel_id, last_scanned_message_id, status, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                channel_id              = excluded.channel_id,
                last_scanned_message_id = excluded.last_scanned_message_id,
                status                  = excluded.status,
                updated_at              = excluded.updated_at
            """,
            (
                int(guild_id),
                int(channel_id) if channel_id is not None else None,
                int(last_scanned_message_id) if last_scanned_message_id is not None else None,
                str(status),
                now,
            ),
        )
        await db.commit()


async def scan_guild_boost_history(
    guild: Any,
    *,
    batch_size: int = SCAN_BATCH_SIZE,
    max_pages: int = MAX_BOOTSTRAP_PAGES_PER_TICK,
    inter_page_delay: float = INTER_PAGE_DELAY_SECONDS,
) -> dict[str, Any]:
    """Scan `guild.system_channel` in bounded, resumable batches and persist
    both `member_boost_events` and `member_boost_scan_state`.

    Handles:
      * First-time bootstrap or system-channel change: computes `earliest_dt`
        across active guild boosters (`min(m.premium_since)`). If there are no
        active boosters, anchors `last_scanned_message_id` to the channel's
        latest message (or `discord.utils.time_snowflake(now)`) with `status='ok'`.
        Otherwise scans forward from `earliest_dt` in bounded pages (`oldest_first=True`),
        saving `status='bootstrapping'` until caught up (`status='ok'`).
      * Incremental restart/catch-up (`status='ok'` or `'bootstrapping'` with a
        saved `last_scanned_message_id` on the same `channel_id`): scans forward
        with `after=Object(id=last_scanned_message_id), oldest_first=True`.
      * Missing system channel / disabled notifications / missing permissions /
        `Forbidden` / `NotFound` / `HTTPException`: records explicit diagnostic
        `status` in `member_boost_scan_state` and never raises or invents counts.
    """
    if guild is None or getattr(guild, 'unavailable', False) is True:
        return {"status": "guild_unavailable", "scanned": 0, "recorded": 0, "upgraded_users": set()}

    guild_id = int(guild.id)
    lock = _guild_scan_lock(guild_id)
    if lock.locked():
        return {"status": "busy", "scanned": 0, "recorded": 0, "upgraded_users": set()}

    async with lock:
        # A partial gateway cache cannot establish the earliest current
        # premium_since. Don't anchor past an uncached booster's evidence.
        if getattr(guild, 'chunked', True) is False:
            try:
                await asyncio.wait_for(guild.chunk(cache=True), timeout=30)
            except Exception as exc:
                print(f"[BOOST] guild={guild_id} member chunk failed: {exc}")
            if not guild.chunked:
                return {"status": "incomplete_members", "scanned": 0, "recorded": 0,
                        "upgraded_users": set()}
        # A stale negative cache entry must not erase the only evidence of a
        # second boost. Confirm full losses outside any write transaction.
        members_iter = list(getattr(guild, "members", None) or ())
        if members_iter:
            from utils.boost_roles import verified_member
            async with aiosqlite.connect(DB_PATH) as db:
                await ensure_boost_ledger_tables(db)
                tracked = await (await db.execute(
                    "SELECT DISTINCT user_id, session_premium_since "
                    "FROM member_boost_events WHERE guild_id=?", (guild_id,))).fetchall()
            expired = []
            for uid, saved_session in tracked:
                member = guild.get_member(uid)
                if not hasattr(member, 'premium_since'):
                    continue
                if member.premium_since is None:
                    try:
                        if not await verified_member(guild, uid, None):
                            continue
                    except Exception as exc:
                        print(f"[BOOST] guild={guild_id} user={uid} unboost unverified: {exc}")
                        continue
                elif (normalize_premium_since(member.premium_since) or '') <= saved_session:
                    continue
                expired.append((guild_id, uid, saved_session))
            if expired:
                async with aiosqlite.connect(DB_PATH) as db:
                    await db.executemany(
                        "DELETE FROM member_boost_events WHERE guild_id=? AND user_id=? "
                        "AND session_premium_since=?", expired)
                    await db.commit()

        health = evaluate_bot_guild_boost_collection_health(guild)
        sys_cid = health["system_channel_id"]
        if not sys_cid or not health["can_view_channel"] or not health["can_read_history"]:
            prev = await get_scan_state(guild_id)
            await _upsert_scan_state(
                guild_id,
                sys_cid,
                prev["last_scanned_message_id"] if (prev and prev["channel_id"] == sys_cid) else None,
                health["status"],
            )
            return {
                "status": health["status"],
                "warnings": health["warnings"],
                "scanned": 0,
                "recorded": 0,
                "upgraded_users": set(),
            }

        sys_channel = getattr(guild, "system_channel", None)
        if sys_channel is None and hasattr(guild, "get_channel"):
            sys_channel = guild.get_channel(int(sys_cid))
        if sys_channel is None or not hasattr(sys_channel, "history"):
            await _upsert_scan_state(guild_id, sys_cid, None, "channel_unavailable")
            return {
                "status": "channel_unavailable",
                "warnings": health["warnings"],
                "scanned": 0,
                "recorded": 0,
                "upgraded_users": set(),
            }

        state = await get_scan_state(guild_id)
        same_channel = state is not None and state["channel_id"] == int(sys_cid)
        cursor_id = state["last_scanned_message_id"] if same_channel else None

        active_boosters = [
            m for m in members_iter if getattr(m, "premium_since", None) is not None
        ]

        # Determine starting point if we have no cursor for this channel yet
        if cursor_id is None:
            if not active_boosters:
                anchor_id = getattr(sys_channel, "last_message_id", None)
                if not anchor_id:
                    anchor_id = discord.utils.time_snowflake(datetime.now(timezone.utc))
                status_val = "ok" if health["boost_messages_enabled"] else "boost_notifications_disabled"
                await _upsert_scan_state(guild_id, sys_cid, int(anchor_id), status_val)
                return {
                    "status": status_val,
                    "warnings": health["warnings"],
                    "scanned": 0,
                    "recorded": 0,
                    "upgraded_users": set(),
                }
            earliest_dts = [
                parse_iso_utc(getattr(m, "premium_since", None))
                for m in active_boosters
            ]
            earliest_dts = [dt for dt in earliest_dts if dt is not None]
            start_dt = min(earliest_dts) if earliest_dts else datetime.now(timezone.utc)
            # Step back 120 seconds before the earliest active booster's
            # premium_since to tolerate slight timestamp ordering skew.
            start_ts = max(1420070400.0, start_dt.timestamp() - 120.0)
            cursor_id = discord.utils.time_snowflake(
                datetime.fromtimestamp(start_ts, tz=timezone.utc)
            ) - 1

        scanned = 0
        recorded = 0
        upgraded_users: set[int] = set()
        caught_up = False
        pages_Limit = max(1, int(max_pages))
        limit_per_page = max(1, min(100, int(batch_size)))

        for page_idx in range(pages_Limit):
            if page_idx > 0 and inter_page_delay > 0:
                await asyncio.sleep(inter_page_delay)

            after_obj = discord.Object(id=int(cursor_id))
            page_messages: list[Any] = []
            try:
                async for msg in sys_channel.history(
                    limit=limit_per_page,
                    after=after_obj,
                    oldest_first=True,
                ):
                    page_messages.append(msg)
            except discord.Forbidden:
                await _upsert_scan_state(guild_id, sys_cid, cursor_id, "missing_permissions")
                return {
                    "status": "missing_permissions",
                    "warnings": ["Discord returned 403 Forbidden while reading system channel history."],
                    "scanned": scanned,
                    "recorded": recorded,
                    "upgraded_users": upgraded_users,
                }
            except discord.NotFound:
                await _upsert_scan_state(guild_id, sys_cid, None, "channel_deleted")
                return {
                    "status": "channel_deleted",
                    "warnings": ["System Messages Channel was deleted (404 NotFound)."],
                    "scanned": scanned,
                    "recorded": recorded,
                    "upgraded_users": upgraded_users,
                }
            except discord.HTTPException as exc:
                status_code = getattr(exc, "status", "http_error")
                await _upsert_scan_state(
                    guild_id, sys_cid, cursor_id, f"http_error_{status_code}"
                )
                return {
                    "status": f"http_error_{status_code}",
                    "warnings": [f"Discord HTTP error ({status_code}) while scanning boost history; will retry."],
                    "scanned": scanned,
                    "recorded": recorded,
                    "upgraded_users": upgraded_users,
                }

            if not page_messages:
                caught_up = True
                break

            # Ensure deterministic chronological processing even if a test double
            # yields messages out of order.
            page_messages.sort(key=lambda m: int(m.id))
            for msg in page_messages:
                scanned += 1
                res = await record_boost_system_message(
                    guild, msg, allow_member_fetch=False
                )
                if res["recorded"]:
                    recorded += 1
                if res["user_id"] and res["session_count"] >= 2:
                    upgraded_users.add(int(res["user_id"]))
                if int(msg.id) > int(cursor_id):
                    cursor_id = int(msg.id)

            # Persist checkpoint after every bounded page so restarts never
            # re-scan completed pages.
            page_done = len(page_messages) < limit_per_page
            interim_status = (
                ("ok" if health["boost_messages_enabled"] else "boost_notifications_disabled")
                if page_done
                else "bootstrapping"
            )
            await _upsert_scan_state(guild_id, sys_cid, cursor_id, interim_status)
            if page_done:
                caught_up = True
                break

        final_status = (
            ("ok" if health["boost_messages_enabled"] else "boost_notifications_disabled")
            if caught_up
            else "bootstrapping"
        )
        await _upsert_scan_state(guild_id, sys_cid, cursor_id, final_status)
        return {
            "status": final_status,
            "warnings": health["warnings"],
            "scanned": scanned,
            "recorded": recorded,
            "upgraded_users": upgraded_users,
        }


async def summarize_guild_boosters_verification(guild: Any) -> dict[str, Any]:
    """Summarize all currently active boosters in `guild` after history
    reconciliation, explicitly separating confirmed 2+ boosters from boosters
    whose exact boost count cannot be established from available history.
    """
    members_iter = list(getattr(guild, "members", None) or ()) if guild is not None else []
    active_boosters = [
        m for m in members_iter if getattr(m, "premium_since", None) is not None
    ]
    confirmed_tier2: list[int] = []
    observed_one_only: list[int] = []
    unverified_unknown: list[int] = []

    if not active_boosters:
        return {
            "active_boosters": 0,
            "confirmed_tier2_user_ids": confirmed_tier2,
            "observed_single_user_ids": observed_one_only,
            "unknown_history_user_ids": unverified_unknown,
        }

    guild_id = int(guild.id)
    async with aiosqlite.connect(DB_PATH) as db:
        await ensure_boost_ledger_tables(db)
        for m in active_boosters:
            norm_s = normalize_premium_since(getattr(m, "premium_since", None))
            if not norm_s:
                continue
            total_delta, row_count = await _session_totals(db, guild_id, m.id, norm_s)
            if total_delta >= 2:
                confirmed_tier2.append(int(m.id))
            elif row_count > 0:
                observed_one_only.append(int(m.id))
            else:
                unverified_unknown.append(int(m.id))

    return {
        "active_boosters": len(active_boosters),
        "confirmed_tier2_user_ids": confirmed_tier2,
        "observed_single_user_ids": observed_one_only,
        "unknown_history_user_ids": unverified_unknown,
    }


def compute_rest_channel_permissions(
    guild_id: int | str,
    roles_list: list[dict],
    bot_member: dict | None,
    channel_obj: dict | None,
) -> tuple[bool, bool]:
    """Compute `(can_view_channel, can_read_message_history)` for `bot_member`
    on a Discord REST channel JSON object using standard Discord permission
    hierarchy (`@everyone` -> member roles -> channel `@everyone` overwrite ->
    channel role overwrites -> channel member overwrite).
    """
    if not bot_member or not isinstance(bot_member, dict) or not channel_obj:
        return False, False

    gid_str = str(guild_id)
    member_role_ids = {str(r) for r in (bot_member.get("roles") or [])}
    member_role_ids.add(gid_str)  # @everyone role ID == guild_id

    base_perms = 0
    for r in (roles_list or []):
        if str(r.get("id")) in member_role_ids:
            try:
                base_perms |= int(r.get("permissions") or 0)
            except (TypeError, ValueError):
                continue

    if base_perms & ADMINISTRATOR_PERM:
        return True, True

    perms = base_perms
    overwrites = channel_obj.get("permission_overwrites") or []

    # 1. @everyone channel overwrite
    for ow in overwrites:
        if str(ow.get("id")) == gid_str:
            try:
                perms &= ~int(ow.get("deny") or 0)
                perms |= int(ow.get("allow") or 0)
            except (TypeError, ValueError):
                pass
            break

    # 2. Role channel overwrites (OR all allows, then OR all denies -> apply deny then allow)
    role_allow = 0
    role_deny = 0
    for ow in overwrites:
        ow_id = str(ow.get("id"))
        if ow_id != gid_str and int(ow.get("type", 0) or 0) == 0 and ow_id in member_role_ids:
            try:
                role_allow |= int(ow.get("allow") or 0)
                role_deny |= int(ow.get("deny") or 0)
            except (TypeError, ValueError):
                continue
    perms &= ~role_deny
    perms |= role_allow

    # 3. Member-specific overwrite
    bot_uid = str((bot_member.get("user") or {}).get("id") or bot_member.get("id") or "")
    if bot_uid:
        for ow in overwrites:
            if str(ow.get("id")) == bot_uid and int(ow.get("type", 1) or 1) == 1:
                try:
                    perms &= ~int(ow.get("deny") or 0)
                    perms |= int(ow.get("allow") or 0)
                except (TypeError, ValueError):
                    pass
                break

    can_view = bool(perms & VIEW_CHANNEL_PERM)
    can_history = can_view and bool(perms & READ_MESSAGE_HISTORY_PERM)
    return can_view, can_history


def inspect_dashboard_boost_health(
    guild_id: int | str,
    *,
    scan_state: dict[str, Any] | None = None,
    bot_token: str | None = None,
) -> dict[str, Any]:
    """Evaluate System Messages Channel, boost notification flags, and bot
    channel permissions for the dashboard without blocking or raising.

    Combines cached Discord REST metadata (when `DISCORD_TOKEN` is configured)
    with the bot's persisted `member_boost_scan_state` diagnostic row.
    """
    import os
    from dashboard.utils import role_validation as _rv
    from dashboard.utils.discord_guild_cache import get_or_load
    from dashboard.utils.role_validation import fetch_guild_roles_and_bot_member
    _http_get = _rv._req.get

    warnings: list[str] = []
    status = "unknown"
    sys_channel_id: str | None = None
    sys_channel_name: str | None = None
    boost_messages_enabled: bool | None = None
    can_view: bool | None = None
    can_history: bool | None = None

    token = (bot_token if bot_token is not None else os.getenv("DISCORD_TOKEN", "")).strip()
    if token:
        def _load_guild_meta():
            try:
                resp = _http_get(
                    f"https://discord.com/api/v10/guilds/{guild_id}",
                    headers={"Authorization": f"Bot {token}"},
                    timeout=5,
                )
                if resp.status_code != 200:
                    return (None, f"Discord {resp.status_code}"), False
                data = resp.json()
                if not isinstance(data, dict):
                    return (None, "Malformed guild payload"), False
                return (data, None), True
            except Exception as exc:
                return (None, f"Network error ({type(exc).__name__})"), False

        def _load_channels_meta():
            try:
                resp = _http_get(
                    f"https://discord.com/api/v10/guilds/{guild_id}/channels",
                    headers={"Authorization": f"Bot {token}"},
                    timeout=5,
                )
                if resp.status_code != 200:
                    return (None, f"Discord {resp.status_code}"), False
                data = resp.json()
                if not isinstance(data, list) or any(not isinstance(c, dict) for c in data):
                    return (None, "Malformed channels payload"), False
                return (data, None), True
            except Exception as exc:
                return (None, f"Network error ({type(exc).__name__})"), False

        def _load_roles_meta():
            val = fetch_guild_roles_and_bot_member(int(guild_id), bot_token=token)
            r_val, m_val, e_val = val
            m_stat = (m_val or {}).get("_bot_status") if isinstance(m_val, dict) else None
            ok_cache = e_val is None and r_val is not None and m_stat != "unknown"
            return val, ok_cache

        guild_data, g_err = get_or_load("guild_meta", guild_id, token, _load_guild_meta)
        if isinstance(guild_data, dict) and not g_err:
            raw_sys = guild_data.get("system_channel_id")
            sys_channel_id = str(raw_sys) if raw_sys else None
            raw_flags = int(guild_data.get("system_channel_flags") or 0)
            boost_messages_enabled = not bool(raw_flags & SUPPRESS_PREMIUM_SUBSCRIPTIONS_FLAG)

            if not sys_channel_id:
                status = "missing_system_channel"
                warnings.append(
                    "No System Messages Channel is configured in Discord Server Settings -> Engagement. "
                    "Discord will not post boost system messages, so Booster Level 2 cannot be detected automatically."
                )
            if boost_messages_enabled is False:
                if status == "unknown":
                    status = "boost_notifications_disabled"
                warnings.append(
                    "'Send a message when someone boosts this server' is disabled in Discord Server Settings -> Engagement. "
                    "Enable it so Nero can detect 2nd boosts."
                )

            if sys_channel_id:
                channels_data, ch_err = get_or_load(
                    "channels", guild_id, token, _load_channels_meta
                )
                roles_data, bot_mem, r_err = get_or_load(
                    "roles", guild_id, token, _load_roles_meta
                )
                if isinstance(channels_data, list) and not ch_err:
                    ch_obj = next(
                        (c for c in channels_data if str(c.get("id")) == sys_channel_id),
                        None,
                    )
                    if ch_obj is None:
                        status = "channel_unavailable"
                        warnings.append(
                            f"Configured System Messages Channel ({sys_channel_id}) could not be found in this server."
                        )
                    else:
                        sys_channel_name = ch_obj.get("name")
                        if isinstance(roles_data, list) and isinstance(bot_mem, dict) and not r_err:
                            can_view, can_history = compute_rest_channel_permissions(
                                guild_id, roles_data, bot_mem, ch_obj
                            )
                            ch_label = f"#{sys_channel_name}" if sys_channel_name else sys_channel_id
                            if not can_view:
                                status = "missing_view_channel"
                                warnings.append(
                                    f"Nero is missing 'View Channel' permission in System Messages Channel {ch_label}."
                                )
                            elif not can_history:
                                status = "missing_read_history"
                                warnings.append(
                                    f"Nero is missing 'Read Message History' permission in System Messages Channel {ch_label} "
                                    "(restart/history backfill for Booster Level 2 will be unavailable)."
                                )
                            elif status == "unknown":
                                status = "ok"

    # Incorporate persisted bot scan_state warnings if REST inspection was unavailable or reported an error
    if scan_state:
        persisted_status = str(scan_state.get("status") or "")
        if not sys_channel_id and scan_state.get("channel_id"):
            sys_channel_id = str(scan_state["channel_id"])
        status_messages = {
            "missing_system_channel": (
                "No System Messages Channel is configured in Discord Server Settings -> Engagement. "
                "Booster Level 2 cannot be detected automatically."
            ),
            "boost_notifications_disabled": (
                "'Send a message when someone boosts this server' is disabled in Discord Server Settings -> Engagement."
            ),
            "missing_view_channel": (
                "Nero lacks 'View Channel' permission in the server's System Messages Channel."
            ),
            "missing_read_history": (
                "Nero lacks 'Read Message History' permission in the server's System Messages Channel."
            ),
            "missing_permissions": (
                "Discord denied access (403 Forbidden) when Nero tried to read the System Messages Channel."
            ),
            "channel_unavailable": (
                "The server's System Messages Channel is inaccessible to Nero."
            ),
            "channel_deleted": (
                "The server's System Messages Channel was deleted or could not be found."
            ),
        }
        if persisted_status in status_messages and not warnings:
            status = persisted_status
            warnings.append(status_messages[persisted_status])
        elif status == "unknown" and persisted_status:
            status = persisted_status

    return {
        "healthy": len(warnings) == 0 and status in ("ok", "bootstrapping"),
        "status": status,
        "system_channel_id": sys_channel_id,
        "system_channel_name": sys_channel_name,
        "boost_messages_enabled": boost_messages_enabled,
        "can_view_channel": can_view,
        "can_read_history": can_history,
        "scan_state": scan_state,
        "warnings": warnings,
    }
