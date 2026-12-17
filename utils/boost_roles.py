"""Authoritative Booster entitlement, delivery, enforcement and recovery.

ONE evaluation path
-------------------
``evaluate()`` is the only place that decides whether a member is entitled to a
Booster-governed role. Every grant, restoration and removal asks it:

    ELIGIBLE    verified evidence the member qualifies  -> keep / grant / restore
    INELIGIBLE  verified evidence the member does not   -> remove (auto_remove_on_unboost)
    UNKNOWN     missing/ambiguous evidence or API fault -> keep what is held,
                                                           never grant, retry later

Missing evidence is never INELIGIBLE. The source of a role assignment never
decides entitlement: an administrator, moderator, another bot or the member may
remove a reward role, and a still-eligible member gets it back. A previous
``suppressed``/``retired`` row is not a permanent opt-out.

Discord API limits this module works around (see utils/boost_ledger.py and the
remediation report for the sources):
  * ``discord.Member`` exposes only ``premium_since``; there is NO per-member
    boost count. ``Guild.premium_subscription_count`` is the server-wide total
    and is never read as an individual's contribution. ``premium_since`` can
    also be absent from a member payload (UNKNOWN, not "not boosting").
  * A member dropping 2 boosts to 1 inside one continuous session produces NO
    gateway event and no field change. The only evidence is the positive boost
    system messages (MessageType 8..11) recorded in ``member_boost_events``.
    Absence of a message is only treated as INELIGIBLE when the session's
    *first* message was observed and the history scan is caught up past the
    session start by a grace window - otherwise it stays UNKNOWN. Consequences
    are documented, never claimed solved.
  * The boost system channel can be missing, unreadable, notifications can be
    disabled, messages can be deleted, and the bot can be offline. All of these
    degrade to UNKNOWN.
  * ``on_member_update`` carries no actor. The Audit Log is the only actor
    source and is queried only for a live removal, bounded, and never used to
    blame someone on a "most recent entry" guess.

The removal-protection projection in ``utils/timed_ownership.py``
(``booster_role_entitlements`` / ``role_removal_blocked``) answers a different
question - "may ANOTHER system remove this role?" - so it stays a separate,
deliberately conservative view. It never grants and it keeps a held role whose
count is unknown, i.e. it can only ever keep more than evaluate() would, never
less. Both read the same ``_booster_level_for``/``get_session_boost_count``
evidence, and neither treats missing evidence as ineligibility.

Self-service roles (colour picks, Booster-only Reaction Roles) use the same
ELIGIBLE/INELIGIBLE/UNKNOWN verdict for whether they may be HELD (ineligible =>
remove), but are never auto-granted: their grant also needs the member's own
selection, which Nero cannot fabricate without overriding an opt-out.
"""
from __future__ import annotations

import asyncio
import time
import weakref
from datetime import datetime, timezone

import aiosqlite

import database
from utils.boost_ledger import (
    _session_totals, normalize_premium_since, parse_iso_utc, resolve_effective_booster_level,
)
from utils.formatters import now_iso
from utils.permissions import check_bot_role_position, is_discord_managed_role
from utils.timed_ownership import _booster_level_for, is_ambiguous_discord_role_error, role_removal_blocked

ELIGIBLE, INELIGIBLE, UNKNOWN = 'eligible', 'ineligible', 'unknown'

REWARD_KIND, COLOUR_KIND, REACTION_KIND = 'reward', 'colour', 'reaction'

# deliver_pending() outcomes. Only the first two mean Discord confirmed the
# role is on the member, and only those may feed a "role restored" alert.
DELIVERED = 'delivered'
ALREADY_HELD = 'already_held'
NOT_PENDING = 'not_pending'
NOT_ELIGIBLE = 'not_eligible'
UNASSIGNABLE = 'unassignable'
FAILED = 'failed'
UNCERTAIN = 'uncertain'
UNVERIFIED = 'unverified'
CONFIRMED_OUTCOMES = frozenset({DELIVERED, ALREADY_HELD})

# A history scan that has advanced this far past the session start, from a
# scan state that reached the end of the channel, may prove a lower count.
LOWER_COUNT_GRACE_SECONDS = 120
# ...and only when the session's own first boost message is in evidence.
# A later message alone cannot prove the earlier ones were never sent.
SESSION_START_WINDOW_SECONDS = 600

# Restoration spacing for a documented delivery that keeps disappearing, so
# Nero restores a removed entitlement without fighting a removal loop every
# 45-second pass. Never permanent: the next attempt always becomes due.
RESTORE_MIN_SECONDS, RESTORE_MAX_SECONDS = 45, 900
# An in-flight grant whose outcome never came back (408, timeout, killed
# worker) is re-attempted after this settle window. Member.add_roles() is
# idempotent, so re-sending cannot duplicate a role; leaving the row in_flight
# forever would strand a member who is still entitled to it.
IN_FLIGHT_SETTLE_SECONDS = 300


# Diagnostic throttling only; no eligibility or delivery decision depends on it.
_warnings = {}


def warn(key, message):
    now = time.monotonic()
    previous = _warnings.get(key)
    if not previous or previous[0] != message or now - previous[1] >= 900:
        print(f"[BOOST] {message}")
        _warnings[key] = message, now
        if len(_warnings) > 4096:
            _warnings.pop(next(iter(_warnings)))


def assignable(guild, rid):
    role = guild.get_role(rid)
    valid, reason = check_bot_role_position(guild, role)
    if not valid:
        warn((guild.id, rid), f"guild={guild.id} role={rid} configuration: {reason}")
        return None
    _warnings.pop((guild.id, rid), None)
    return role


def current_member(guild, uid, session):
    """A queued event object is not proof of the current boost session."""
    if getattr(guild, 'unavailable', False) is True:
        return None
    member = guild.get_member(uid)
    if member is None or not hasattr(member, 'premium_since'):
        return None
    if session is None:
        return member if member.premium_since is None else None
    return member if normalize_premium_since(member.premium_since) == session else None


async def verified_member(guild, uid, session):
    """Verify a prospective mutation with Discord, not every periodic poll."""
    if not current_member(guild, uid, session):
        return None
    live = await guild.fetch_member(uid)
    if not live or live.id != uid or not hasattr(live, 'premium_since'):
        raise RuntimeError('Could not verify current member')
    if (live.premium_since is not None and not session
            or normalize_premium_since(live.premium_since) != session):
        return None
    return live if current_member(guild, uid, session) else None


def holds(member, rid):
    return any(r.id == rid for r in member.roles)


async def _config(db, gid):
    row = await (await db.execute(
        "SELECT boost1_role_id, boost2_role_id, auto_remove_on_unboost "
        "FROM boost_config WHERE guild_id=? AND enabled=1", (gid,))).fetchone()
    if not row:
        return {}, False
    # If both tiers share an ID, tier one is sufficient and losing tier two
    # must not retire that reward. Either role MAY be Discord's own native,
    # integration-managed Server Booster role (an admin can point either
    # config slot at it); is_discord_managed_role()/assignable() is what
    # guarantees Nero never grants or removes it.
    return {int(rid): level for rid, level in ((row[1], 2), (row[0], 1)) if rid}, bool(row[2])


async def managed_roles(db, gid):
    """Every Booster-governed role in one guild, with its lowest requirement.

    ``{role_id: {'level': int, 'kinds': frozenset[str]}}`` - kinds are
    REWARD_KIND (configured reward), COLOUR_KIND (``boost_color_roles``) and
    REACTION_KIND (``booster_only`` button or select option). The lowest level
    across every slot decides, so a role configured both as a tier-2 reward and
    as a level-1 colour is never retired from a member who still qualifies for
    the colour.
    """
    managed: dict[int, dict] = {}

    def add(role_id, level, kind):
        try:
            rid = int(role_id)
        except (TypeError, ValueError):
            return
        if rid in (0, gid):
            return  # @everyone / native ids are never managed here
        try:
            lvl = max(1, int(level or 1))
        except (TypeError, ValueError):
            lvl = 1
        entry = managed.get(rid)
        if entry is None:
            managed[rid] = {'level': lvl, 'kinds': {kind}}
        else:
            entry['level'] = min(entry['level'], lvl)
            entry['kinds'].add(kind)

    rewards, _ = await _config(db, gid)
    for rid, level in rewards.items():
        add(rid, level, REWARD_KIND)
    for rid, level in await (await db.execute(
            'SELECT role_id, MIN(requires_boost_level) FROM boost_color_roles '
            'WHERE guild_id=? GROUP BY role_id', (gid,))).fetchall():
        add(rid, level, COLOUR_KIND)
    for (rid,) in await (await db.execute('''
            SELECT role_id FROM reaction_roles WHERE guild_id=?1 AND booster_only=1
            UNION SELECT o.role_id FROM reaction_role_select_options o
            JOIN reaction_role_selects s ON s.id=o.select_id
            WHERE s.guild_id=?1 AND o.booster_only=1''', (gid,))).fetchall():
        add(rid, 1, REACTION_KIND)
    return managed


async def requirements(db, gid, rewards):
    """Backwards-compatible ``({role_id: level}, colour_role_ids)`` view of
    :func:`managed_roles`. ``rewards`` is the caller's already-read config so a
    disabled config can still be described to callers that check first."""
    managed = await managed_roles(db, gid)
    need = {rid: info['level'] for rid, info in managed.items()}
    for rid, level in (rewards or {}).items():
        try:
            rid = int(rid)
            lvl = max(1, int(level or 1))
        except (TypeError, ValueError):
            continue
        need[rid] = min(need.get(rid, lvl), lvl)
    colours = {rid for rid, info in managed.items() if COLOUR_KIND in info['kinds']}
    return need, colours


async def conflicts_with_mvp(db, gid, rid):
    return await (await db.execute(
        'SELECT 1 FROM mvp_config WHERE guild_id=? AND mvp_role_id=? AND enabled=1',
        (gid, rid))).fetchone() is not None


async def _latest(db, gid, uid, rid):
    return await (await db.execute(
        "SELECT session_premium_since,status FROM member_boost_role_state "
        "WHERE guild_id=? AND user_id=? AND role_id=? ORDER BY session_premium_since DESC LIMIT 1",
        (gid, uid, rid))).fetchone()


async def session_statuses(gid, uid, session, role_ids):
    """``{role_id: status}`` for one member's current boost session.

    Read before a reconciliation pass so a caller can tell a first delivery
    from the restoration of a documented one (only the latter is alert-worthy).
    """
    role_ids = [int(r) for r in role_ids or ()]
    if not role_ids or not session:
        return {}
    async with aiosqlite.connect(database.DB_PATH) as db:
        rows = await (await db.execute(
            "SELECT role_id, status FROM member_boost_role_state "
            "WHERE guild_id=? AND user_id=? AND session_premium_since=? "
            f"AND role_id IN ({','.join('?' for _ in role_ids)})",
            (int(gid), int(uid), session, *role_ids))).fetchall()
    return {int(rid): str(status) for rid, status in rows}


# Nero's own role changes not yet seen on the gateway. In memory on purpose:
# gateway events are not replayed after a restart.
_echoes = {}
_ECHO_TTL = 120
_backoff = {}  # (guild, user, role) -> (retry_at, delay) for removals
_restore = {}  # (guild, user, role) -> (next_attempt, delay) for restores
_gates = weakref.WeakKeyDictionary()


def reset_runtime_state():
    """A newly loaded cog starts with no expected echoes and no backoff."""
    _echoes.clear()
    _backoff.clear()
    _restore.clear()


def expect_removal(gid, uid, rid):
    if len(_echoes) > 4096:
        _echoes.pop(next(iter(_echoes)))
    _echoes[gid, uid, rid] = time.monotonic() + _ECHO_TTL


def take_removal(gid, uid, rid):
    return _echoes.pop((gid, uid, rid), 0) > time.monotonic()


def _defer(key):
    """Wait 45s, doubling to 15 minutes, before enforce() retries this removal."""
    delay = min(_backoff.get(key, (0, 0))[1] * 2 or 45, 900)
    if len(_backoff) > 4096:
        _backoff.pop(next(iter(_backoff)))
    _backoff[key] = time.monotonic() + delay, delay


def _restore_due(key):
    entry = _restore.get(key)
    return not entry or entry[0] <= time.monotonic()


def _defer_restore(key):
    delay = min((_restore.get(key, (0, 0))[1] * 2) or RESTORE_MIN_SECONDS, RESTORE_MAX_SECONDS)
    if len(_restore) > 4096:
        _restore.pop(next(iter(_restore)))
    _restore[key] = (time.monotonic() + delay, delay)


async def _in_flight_retryable(db, key):
    """True once an unconfirmed grant has been unanswered long enough to retry."""
    row = await (await db.execute(
        "SELECT updated_at FROM member_boost_role_state WHERE guild_id=? AND user_id=? "
        "AND role_id=? AND session_premium_since=?", key)).fetchone()
    if not row:
        return True
    stamp = parse_iso_utc(row[0])
    if stamp is None:
        return True
    return (datetime.now(timezone.utc) - stamp).total_seconds() >= IN_FLIGHT_SETTLE_SECONDS


def _restore_settled(key):
    """A role held past its deferral window is stable again: stop spacing."""
    entry = _restore.get(key)
    if entry and entry[0] <= time.monotonic():
        _restore.pop(key, None)


async def _earliest_event(db, guild_id, user_id, session):
    row = await (await db.execute(
        "SELECT created_at FROM member_boost_events "
        "WHERE guild_id=? AND user_id=? AND session_premium_since=? AND boost_delta>0 "
        "ORDER BY julianday(created_at) ASC LIMIT 1",
        (int(guild_id), int(user_id), session))).fetchone()
    return parse_iso_utc(row[0]) if row else None


async def evaluate(db, guild, member, need):
    """The one Booster entitlement verdict: ELIGIBLE / INELIGIBLE / UNKNOWN.

    ``need`` is the lowest boost level that justifies the role. Never invents a
    count: without positive per-member evidence the answer is UNKNOWN, which
    callers treat as "keep what is held, grant nothing new".
    """
    need = max(1, int(need or 1))
    if member is None or not hasattr(member, 'premium_since'):
        return UNKNOWN
    if getattr(guild, 'unavailable', False) is True:
        return UNKNOWN
    session = normalize_premium_since(member.premium_since)
    if not session:
        return INELIGIBLE
    if need <= 1:
        return ELIGIBLE
    level, _confirmed = await resolve_effective_booster_level(
        guild.id, member.id, member=member, db=db)
    if level >= need:
        return ELIGIBLE
    wrapper_level, wrapper_known = _booster_level_for(member)
    if wrapper_known:
        # An explicit per-member count (caller-supplied wrapper / test double).
        return INELIGIBLE if wrapper_level < need else ELIGIBLE
    total, events = await _session_totals(db, guild.id, member.id, session)
    if events <= 0 or total >= need:
        return UNKNOWN
    if not await _history_proves_lower_count(db, guild, member, session):
        return UNKNOWN
    return INELIGIBLE


async def _history_proves_lower_count(db, guild, member, session):
    row = await (await db.execute(
        'SELECT channel_id,status,updated_at FROM member_boost_scan_state WHERE guild_id=?',
        (guild.id,))).fetchone()
    if not row or str(row[1]) != 'ok' or row[0] != getattr(guild, 'system_channel_id', None):
        return False
    scanned, since = parse_iso_utc(row[2]), parse_iso_utc(session)
    if not scanned or not since or (scanned - since).total_seconds() < LOWER_COUNT_GRACE_SECONDS:
        return False
    earliest = await _earliest_event(db, guild.id, member.id, session)
    if earliest is None:
        return False
    return 0 <= (earliest - since).total_seconds() <= SESSION_START_WINDOW_SECONDS


async def entitlement(db, guild, member, need):
    """Deprecated alias of :func:`evaluate`, kept for existing callers/tests."""
    return await evaluate(db, guild, member, need)


def _label(info):
    kinds = info['kinds']
    if COLOUR_KIND in kinds:
        return 'colour role'
    if REACTION_KIND in kinds:
        return 'booster-only role'
    return 'role'


async def enforce(guild, uid):
    """Remove Booster-governed roles the member is verifiably NOT entitled to.

    Removal only, and only for INELIGIBLE: UNKNOWN keeps every held role.
    Restoration/granting is decided by observe()/deliver_pending() from the same
    evaluate() verdict, so there is exactly one entitlement path. Respects
    ``auto_remove_on_unboost`` and every independent entitlement.
    """
    from utils.equip_engine import slot_lock
    member = guild.get_member(uid)
    if member is None or not hasattr(member, 'premium_since'):
        return
    if getattr(guild, 'unavailable', False) is True:
        return
    async with aiosqlite.connect(database.DB_PATH) as db:
        _rewards, auto_remove = await _config(db, guild.id)
        if not auto_remove:
            return
        managed = await managed_roles(db, guild.id)
    if not managed:
        return
    held = {r.id for r in (getattr(member, 'roles', None) or ())}
    session = normalize_premium_since(member.premium_since)
    for rid, info in managed.items():
        if rid not in held:
            continue
        key = guild.id, uid, rid
        if _backoff.get(key, (0, 0))[0] > time.monotonic():
            continue
        async with aiosqlite.connect(database.DB_PATH) as db:
            if await evaluate(db, guild, member, info['level']) != INELIGIBLE:
                continue
        role = assignable(guild, rid)
        if not role:
            continue
        gate = _gates.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(4))
        async with gate, slot_lock(guild.id, uid):
            try:
                await retire_locked(
                    guild, uid, role, _label(info),
                    session=session,
                    required_level=info['level'] if session else None,
                    reward=REWARD_KIND in info['kinds'])
            except Exception as exc:
                _defer(key)
                warn((guild.id, uid, rid, 'enforce'),
                     f"guild={guild.id} user={uid} role={rid} check failed: {exc}")
        live = guild.get_member(uid)
        if live and not holds(live, rid):
            _backoff.pop(key, None)


async def _discard(key, stamp):
    """A boundary removal that did not happen leaves no current-session record."""
    async with aiosqlite.connect(database.DB_PATH) as db:
        await db.execute("""
            DELETE FROM member_boost_role_state
            WHERE guild_id=? AND user_id=? AND role_id=? AND session_premium_since=?
              AND status='removing' AND updated_at=?
        """, (*key, stamp))
        await db.commit()


async def _store(db, key, status):
    """Caller holds BEGIN IMMEDIATE. The timestamp also fences late completions."""
    stamp = now_iso()
    await db.execute("""
        INSERT INTO member_boost_role_state
            (guild_id,user_id,role_id,session_premium_since,status,updated_at)
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(guild_id,user_id,role_id,session_premium_since) DO UPDATE SET
            status=excluded.status, updated_at=excluded.updated_at
    """, (*key, status, stamp))
    return stamp


async def _finish(key, operation, stamp, result):
    async with aiosqlite.connect(database.DB_PATH) as db:
        await db.execute("""
            UPDATE member_boost_role_state SET status=?, updated_at=?
            WHERE guild_id=? AND user_id=? AND role_id=? AND session_premium_since=?
              AND status=? AND updated_at=?
        """, (result, now_iso(), *key, operation, stamp))
        await db.commit()


async def _claim_current(db, key, operation, stamp, settings):
    # COMMIT itself yields. A concurrent config change, new session or
    # recorded removal can invalidate the request before it goes on the wire.
    gid, uid, rid, session = key
    if await _config(db, gid) != settings:
        return False
    if operation == 'in_flight' and await conflicts_with_mvp(db, gid, rid):
        return False
    row = await (await db.execute(
        "SELECT session_premium_since,status,updated_at FROM member_boost_role_state "
        "WHERE guild_id=? AND user_id=? AND role_id=? ORDER BY session_premium_since DESC LIMIT 1",
        (gid, uid, rid))).fetchone()
    return row == (session, operation, stamp)


async def observe(db, guild, uid, session, *, new_session=False, earned=(), removed=(),
                  deliver=True):
    """Record the session's delivery state and reserve the grants it implies.

    Eligibility-driven, for the configured reward roles only: every reward the
    member is verifiably ELIGIBLE for and does not hold is reserved as
    ``pending``; possession with a verified verdict is recorded as
    ``delivered``. An UNKNOWN verdict never grants and never removes, and a
    legacy ``suppressed``/``retired``/``unverified`` row is retryable rather
    than a permanent opt-out. ``new_session``/``earned``/``removed`` are
    retained for callers that describe the evidence; the verdict already
    accounts for it.
    """
    member = current_member(guild, uid, session)
    if not session or not member:
        return []
    rewards, _ = await _config(db, guild.id)
    if not rewards:
        return []
    pending = []
    for rid, tier in rewards.items():
        role = guild.get_role(rid)
        if role and is_discord_managed_role(guild, role):
            assignable(guild, rid)  # report invalid configuration once
            continue
        key = guild.id, uid, rid, session
        previous = await _latest(db, *key[:3])
        if previous and previous[0] > session:
            continue  # a late event from an older session cannot overwrite this one
        status = previous[1] if previous and previous[0] == session else None
        member = current_member(guild, uid, session)
        if not member:
            return []
        state = await evaluate(db, guild, member, tier)
        present = holds(member, rid)
        if present:
            # Held plus verified eligibility is the only delivery claim made.
            if state == ELIGIBLE:
                if status != 'delivered':
                    await _store(db, key, 'delivered')
                _restore_settled(key[:3])
            continue
        if state == ELIGIBLE:
            if status == 'in_flight':
                # An earlier request may still be on the wire, so a fresh claim
                # is never re-sent blind. Once it has gone unanswered past the
                # settle window it IS retried (spaced, never permanent): the
                # member is still eligible and add_roles() is idempotent, so an
                # ambiguous 408/500 must not strand the reward forever.
                if not await _in_flight_retryable(db, key):
                    warn(key, f"guild={guild.id} user={uid} role={rid} delivery unconfirmed; waiting")
                    continue
                if not _restore_due(key[:3]):
                    continue
                _defer_restore(key[:3])
                warn(key, f"guild={guild.id} user={uid} role={rid} unconfirmed delivery; retrying")
                await _store(db, key, 'pending')
                pending.append(rid)
                continue
            if status in ('pending', 'delivered') and not _restore_due(key[:3]):
                continue  # a documented restoration is spaced out, never dropped
            if status == 'delivered' and deliver:
                _defer_restore(key[:3])
            if status != 'pending':
                await _store(db, key, 'pending')
            pending.append(rid)
            continue
        # INELIGIBLE or UNKNOWN with the role absent: nothing is granted.
        # A reservation that can no longer be justified is closed so a later
        # eligibility recovery is a fresh, evidence-backed decision.
        if state == INELIGIBLE and status == 'pending':
            await _store(db, key, 'retired')
    return pending


async def _verify(guild, uid, rid, present):
    """discord.py's add/remove_roles need not update the gateway cache inline."""
    member = guild.get_member(uid)
    if member and holds(member, rid) == present:
        return member
    try:
        return await guild.fetch_member(uid)
    except Exception as exc:
        print(f"[BOOST] guild={guild.id} user={uid} role={rid} verification failed: {exc}")
        return None


def _ambiguous(exc, **kwargs):
    # HTTP 408 is a request timeout, not proof the role was never applied.
    return getattr(exc, 'status', None) == 408 or is_ambiguous_discord_role_error(exc, **kwargs)


async def deliver_pending(guild, uid, rid, session):
    """Claim and deliver exactly one pending reward. Caller holds the slot lock.

    Returns one of the outcome constants. Only DELIVERED / ALREADY_HELD mean the
    role is confirmed on the member; a caller must never report a restoration
    for any other outcome. A refused preflight (UNKNOWN entry, stale claim,
    config change, MVP conflict, unassignable role) sends no request.
    """
    if not assignable(guild, rid):
        return UNASSIGNABLE
    key = guild.id, uid, rid, session
    async with aiosqlite.connect(database.DB_PATH) as db:
        await db.execute('BEGIN IMMEDIATE')
        rewards, auto_remove = await _config(db, guild.id)
        member = current_member(guild, uid, session)
        if not member or rid not in rewards or await _latest(db, *key[:3]) != (session, 'pending'):
            return NOT_PENDING
        if await conflicts_with_mvp(db, guild.id, rid):
            warn((guild.id, rid, 'mvp'), f"guild={guild.id} role={rid} conflicts with exclusive MVP role")
            return NOT_ELIGIBLE
        tier = rewards[rid]
        # Cheap verdict from cached state BEFORE any REST read: UNKNOWN never
        # reaches the network, so a periodic pass cannot hammer Discord for a
        # member whose evidence is incomplete.
        if await evaluate(db, guild, member, tier) != ELIGIBLE:
            return NOT_ELIGIBLE
        await db.commit()
    live = await verified_member(guild, uid, session)
    if not live:
        return UNVERIFIED
    async with aiosqlite.connect(database.DB_PATH) as db:
        await db.execute('BEGIN IMMEDIATE')
        rewards, auto_remove = await _config(db, guild.id)
        member = current_member(guild, uid, session)
        if not member or rid not in rewards or await _latest(db, *key[:3]) != (session, 'pending'):
            return NOT_PENDING
        if await conflicts_with_mvp(db, guild.id, rid):
            return NOT_ELIGIBLE
        tier = rewards[rid]
        if await evaluate(db, guild, live, tier) != ELIGIBLE:
            return NOT_ELIGIBLE
        if holds(live, rid) or holds(member, rid):
            await _store(db, key, 'delivered')
            await db.commit()
            return ALREADY_HELD
        stamp = await _store(db, key, 'in_flight')
        await db.commit()
        authorized = await _claim_current(db, key, 'in_flight', stamp, (rewards, auto_remove))

    member = current_member(guild, uid, session)
    role = assignable(guild, rid)
    if not authorized or not member or not role:
        await _finish(key, 'in_flight', stamp, 'pending')  # no request was sent
        return NOT_PENDING
    if holds(member, rid):
        await _finish(key, 'in_flight', stamp, 'delivered')
        return ALREADY_HELD
    try:
        await member.add_roles(role, reason="Server boost reward")
    except Exception as exc:
        print(f"[BOOST] guild={guild.id} user={uid} role={rid} grant failed: {type(exc).__name__}: {exc}")
        if not _ambiguous(exc, member=member, role=role):
            await _finish(key, 'in_flight', stamp, 'pending')
            return FAILED
        observed = await _verify(guild, uid, rid, True)
        if observed:
            if holds(observed, rid):
                await _finish(key, 'in_flight', stamp, 'delivered')
                return DELIVERED
            # Verified absent: the ambiguous request did not take effect, so the
            # obligation stays pending and retryable instead of being stranded.
            await _finish(key, 'in_flight', stamp, 'pending')
            return FAILED
        warn(key, f"guild={guild.id} user={uid} role={rid} uncertain delivery; will retry")
        return UNCERTAIN
    # A successful Discord response confirms delivery even if the role is
    # already gone by the next read. A concurrent suppression wins the CAS.
    await _finish(key, 'in_flight', stamp, 'delivered')
    if auto_remove and current_member(guild, uid, None):
        await retire_locked(guild, uid, role, 'role', session=session, reward=True)
    return DELIVERED


async def reconcile_inactive_locked(guild, uid, rid, session, status, stamp):
    """Resolve an interrupted or offline full unboost under the slot lock."""
    member = current_member(guild, uid, None)
    if not member:
        return
    key = guild.id, uid, rid, session
    if not holds(member, rid):
        # Close a satisfied obligation, including an unconfirmed grant for a
        # member who is no longer boosting: there is nothing left to deliver.
        # A future manual grant to this non-booster is not part of it.
        live = await verified_member(guild, uid, None)
        if live and not holds(live, rid):
            await _finish(key, status, stamp, 'retired')
        return
    if status == 'removing':
        warn(key, f"guild={guild.id} user={uid} role={rid} uncertain removal; verify manually")
        return
    role = assignable(guild, rid)
    if role:
        await retire_locked(guild, uid, role, 'role', session=session, reward=True)


async def retire_locked(guild, uid, role, label, *, session=None, required_level=None,
                        reward=False):
    """Retire a reward, colour or Booster-only reaction role under slot_lock.

    With `required_level` (an active session) removal happens only when
    evaluate() is INELIGIBLE; UNKNOWN keeps the role.
    """
    rid = role.id
    expected = session if required_level else None
    member = current_member(guild, uid, expected)
    if not member or not holds(member, rid) or not assignable(guild, rid):
        return
    # Only a full unboost retires the whole family. On a tier drop a
    # lower-tier colour (or reward) can still justify this same role ID.
    # Every Booster slot is already weighed by managed_roles() above.
    retiring = 'booster'
    live = await verified_member(guild, uid, expected)
    if not live or not holds(live, rid):
        return
    if required_level and _booster_level_for(live)[0] >= required_level:
        return
    # A live session or another independent entitlement can begin while
    # Discord is answering the preflight. Check *after* that network wait.
    kept = await role_removal_blocked(guild.id, uid, rid, retiring=retiring, member=live)
    if kept:
        _defer((guild.id, uid, rid))
        warn((guild.id, uid, rid, 'kept'), f"Keeping {label} {rid} for {uid}: still {kept}")
        return
    key = guild.id, uid, rid, session
    stamp = None
    async with aiosqlite.connect(database.DB_PATH) as db:
        await db.execute('BEGIN IMMEDIATE')
        rewards, auto_remove = await _config(db, guild.id)
        if not auto_remove or (reward and rid not in rewards):
            return
        if not reward:
            if label == 'colour role':
                config = await (await db.execute(
                    'SELECT MIN(requires_boost_level) FROM boost_color_roles WHERE guild_id=? AND role_id=?',
                    (guild.id, rid))).fetchone()
                if not config[0]:
                    return
            elif not await (await db.execute("""
                SELECT 1 FROM reaction_roles WHERE guild_id=?1 AND role_id=?2 AND booster_only=1
                UNION ALL SELECT 1 FROM reaction_role_select_options o
                JOIN reaction_role_selects s ON s.id=o.select_id
                WHERE s.guild_id=?1 AND o.role_id=?2 AND o.booster_only=1 LIMIT 1
            """, (guild.id, rid))).fetchone():
                return
        member = current_member(guild, uid, expected)
        if not member:
            return
        if required_level:
            managed = await managed_roles(db, guild.id)
            required_level = min(required_level, managed.get(rid, {}).get('level', required_level))
            if await evaluate(db, guild, member, required_level) != INELIGIBLE:
                return
        if session and rid in rewards:
            previous = await _latest(db, *key[:3])
            if previous and previous[0] > session:
                return
            if previous != (session, 'suppressed'):
                stamp = await _store(db, key, 'removing')
        await db.commit()
        authorized = not stamp or await _claim_current(db, key, 'removing', stamp, (rewards, auto_remove))

    member = current_member(guild, uid, expected)
    role = assignable(guild, rid)
    live_level, known = _booster_level_for(member)
    # Only a POSITIVE, fresh reconfirmation (a very-late re-boost to level)
    # aborts here -- mere uncertainty must not, or this late race check would
    # silently defeat the ledger-based decision already made above for every
    # real discord.Member (which never carries a verifiable per-member count,
    # so `known` is always False for one).
    if (not authorized or not member or not role or not holds(member, rid)
            or (required_level and known and live_level >= required_level)):
        if stamp:
            gone = member and not holds(member, rid)
            if not gone and required_level:
                await _discard(key, stamp)
            else:
                await _finish(key, 'removing', stamp, 'retired' if gone else 'delivered')
        return
    expect_removal(guild.id, uid, rid)
    try:
        await member.remove_roles(role, reason='Boost tier reduced' if required_level else 'Boost ended')
    except Exception as exc:
        _defer(key[:3])
        warn((guild.id, uid, rid, 'removal'), f"guild={guild.id} user={uid} role={rid} removal failed: {exc}")
        if not _ambiguous(exc):
            take_removal(guild.id, uid, rid)
            if stamp:
                if required_level:
                    await _discard(key, stamp)
                else:
                    await _finish(key, 'removing', stamp, 'delivered')
            return
    if stamp:
        observed = await _verify(guild, uid, rid, False)
        if observed and not holds(observed, rid):
            await _finish(key, 'removing', stamp, 'retired')
        elif observed and required_level:
            take_removal(guild.id, uid, rid)
            await _discard(key, stamp)  # confirmed still held: retry later
        else:
            warn(key, f"guild={guild.id} user={uid} role={rid} uncertain removal; verify manually")
