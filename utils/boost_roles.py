"""Session-scoped delivery for the two configured custom Booster rewards.

Eligibility (boost_ledger) is necessary, not sufficient. Only an observed new
session/tier, or a definitely undelivered operation, authorizes an add. Never
retry a possibly successful HTTP request just because a role is now absent.
"""
from __future__ import annotations

import asyncio
import time
import weakref

import aiosqlite

import database
from utils.boost_ledger import (
    _session_totals, normalize_premium_since, parse_iso_utc, resolve_effective_booster_level,
)
from utils.formatters import now_iso
from utils.permissions import check_bot_role_position, is_discord_managed_role
from utils.timed_ownership import _booster_level_for, is_ambiguous_discord_role_error, role_removal_blocked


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
    # config slot at it); is_discord_managed_role() is what guards against
    # Nero ever granting/removing it in that case -- see observe(),
    # deliver_pending(), retire_locked() and assignable().
    return {int(rid): level for rid, level in ((row[1], 2), (row[0], 1)) if rid}, bool(row[2])


async def conflicts_with_mvp(db, gid, rid):
    return await (await db.execute(
        'SELECT 1 FROM mvp_config WHERE guild_id=? AND mvp_role_id=? AND enabled=1',
        (gid, rid))).fetchone() is not None


async def _latest(db, gid, uid, rid):
    return await (await db.execute(
        "SELECT session_premium_since,status FROM member_boost_role_state "
        "WHERE guild_id=? AND user_id=? AND role_id=? ORDER BY session_premium_since DESC LIMIT 1",
        (gid, uid, rid))).fetchone()


ELIGIBLE, INELIGIBLE, UNKNOWN = 'eligible', 'ineligible', 'unknown'

# Nero's own role changes not yet seen on the gateway. In memory on purpose:
# gateway events are not replayed after a restart.
_echoes = {}
_ECHO_TTL = 120
_backoff = {}  # (guild, user, role) -> (retry_at, delay)
_gates = weakref.WeakKeyDictionary()


def reset_runtime_state():
    """A newly loaded cog starts with no expected echoes and no backoff."""
    _echoes.clear()
    _backoff.clear()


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


async def requirements(db, gid, rewards):
    """Lowest level that justifies each role ID across every Booster slot."""
    need = dict(rewards)
    colours = dict(await (await db.execute(
        'SELECT role_id, MIN(requires_boost_level) FROM boost_color_roles '
        'WHERE guild_id=? GROUP BY role_id', (gid,))).fetchall())
    for rid, level in colours.items():
        need[rid] = min(need.get(rid, level or 1), level or 1)
    for (rid,) in await (await db.execute('''
            SELECT role_id FROM reaction_roles WHERE guild_id=?1 AND booster_only=1
            UNION SELECT o.role_id FROM reaction_role_select_options o
            JOIN reaction_role_selects s ON s.id=o.select_id
            WHERE s.guild_id=?1 AND o.booster_only=1''', (gid,))).fetchall():
        if rid in need:
            need[rid] = 1
    return need, set(colours)


async def _lower_count_verified(db, guild, session):
    """History is read up to a point safely after this session started."""
    row = await (await db.execute(
        'SELECT channel_id,status,updated_at FROM member_boost_scan_state WHERE guild_id=?',
        (guild.id,))).fetchone()
    if not row or row[1] != 'ok' or row[0] != getattr(guild, 'system_channel_id', None):
        return False
    scanned, since = parse_iso_utc(row[2]), parse_iso_utc(session)
    return bool(scanned and since and (scanned - since).total_seconds() >= 120)


async def entitlement(db, guild, member, need):
    """ELIGIBLE, INELIGIBLE or UNKNOWN. Missing evidence is never INELIGIBLE."""
    if member.premium_since is None:
        return INELIGIBLE
    if need <= 1:
        return ELIGIBLE
    level, _ = await resolve_effective_booster_level(guild.id, member.id, member=member, db=db)
    if level >= need:
        return ELIGIBLE
    if _booster_level_for(member)[1]:
        return INELIGIBLE
    session = normalize_premium_since(member.premium_since)
    _, events = await _session_totals(db, guild.id, member.id, session)
    if events and await _lower_count_verified(db, guild, session):
        return INELIGIBLE
    return UNKNOWN


async def enforce(guild, uid):
    """Remove held Booster roles that are verifiably not earned, whoever added them."""
    from utils.equip_engine import slot_lock
    member = guild.get_member(uid)
    if member is None or not hasattr(member, 'premium_since'):
        return
    async with aiosqlite.connect(database.DB_PATH) as db:
        rewards, auto_remove = await _config(db, guild.id)
        if not auto_remove:
            return
        need, colours = await requirements(db, guild.id, rewards)
    session = normalize_premium_since(member.premium_since)
    for rid, level in need.items():
        if not holds(member, rid) or (rid not in rewards and rid not in colours):
            continue
        key = guild.id, uid, rid
        if _backoff.get(key, (0, 0))[0] > time.monotonic():
            continue
        async with aiosqlite.connect(database.DB_PATH) as db:
            if await entitlement(db, guild, member, level) != INELIGIBLE:
                continue
        role = assignable(guild, rid)
        if not role:
            continue
        gate = _gates.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(4))
        async with gate, slot_lock(guild.id, uid):
            try:
                await retire_locked(
                    guild, uid, role, 'role' if rid in rewards else 'colour role',
                    session=session, required_level=level if session else None,
                    reward=rid in rewards)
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


async def _finish(key, operation, stamp, result):
    async with aiosqlite.connect(database.DB_PATH) as db:
        await db.execute("""
            UPDATE member_boost_role_state SET status=?, updated_at=?
            WHERE guild_id=? AND user_id=? AND role_id=? AND session_premium_since=?
              AND status=? AND updated_at=?
        """, (result, now_iso(), *key, operation, stamp))
        await db.commit()


async def observe(db, guild, uid, session, *, new_session=False, earned=(), removed=()):
    """Record evidence and reserve deliveries in the caller's write transaction.

    `waiting` means we witnessed this session before tier 2 was earned.
    `unverified` means we inherited an undocumented absence at bootstrap.
    In particular, reading historical messages does not turn the latter into
    a delivery request. A different, later premium_since starts a new key.
    """
    member = current_member(guild, uid, session)
    if not session or not member:
        return []
    rewards, _ = await _config(db, guild.id)
    if not rewards:
        return []
    level, confirmed = await resolve_effective_booster_level(guild.id, uid, member=member, db=db)
    pending = []
    for rid, tier in rewards.items():
        role = guild.get_role(rid)
        if role and is_discord_managed_role(guild, role):
            assignable(guild, rid)  # report invalid configuration once
            continue
        key = guild.id, uid, rid, session
        previous = await _latest(db, *key[:3])
        if previous and previous[0] > session:
            continue
        fresh = new_session or (previous and previous[0] < session)
        status = previous[1] if previous and previous[0] == session else None
        eligible = level >= tier and (tier == 1 or confirmed)
        member = current_member(guild, uid, session)
        if not member:
            return []
        present = holds(member, rid)
        # Holding a role proves nothing: record no delivery without evidence.
        if present and not eligible:
            continue
        # Current-session evidence can arrive after a boundary retirement.
        regained = status == 'retired' and tier > 1 and eligible
        if status == 'suppressed':
            continue
        if status == 'removing' and not (present and eligible):
            if present:
                warn(key, f"guild={guild.id} user={uid} role={rid} uncertain removal; verify manually")
                continue
            target = 'retired'
        elif status == 'retired' and tier not in earned and (not regained or rid in removed):
            continue  # Nero's own removal/late gateway echo, not an admin opt-out
        elif present:
            target = 'delivered'
        elif rid in removed and eligible and status == 'delivered':
            # A verified admin/mod stripped a *confirmed-delivered* reward from
            # a still-eligible member. Restore it. Scoped to status=='delivered'
            # so a removal racing an in-flight/pending delivery (no confirmed
            # grant yet) still falls through to the suppress branch below --
            # see test_removal_seen_during_pending_preflight_blocks_the_add.
            target = 'pending'
        elif rid in removed or status == 'delivered':
            target = 'suppressed'  # includes a removal while Nero was offline
        elif status == 'in_flight':
            warn(key, f"guild={guild.id} user={uid} role={rid} uncertain delivery; verify manually")
            continue
        elif fresh or tier in earned or status == 'waiting' or regained:
            target = 'pending' if eligible else 'waiting'
        else:
            target = status or 'unverified'
        if target != status:
            await _store(db, key, target)
        if target == 'pending' and eligible:
            pending.append(rid)
        elif target == 'unverified' and eligible:
            warn(key, f"guild={guild.id} user={uid} role={rid} undocumented absence; not restoring")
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
    """Claim exactly one pending operation. Caller holds the member slot lock."""
    if not assignable(guild, rid):
        return
    live = await verified_member(guild, uid, session)
    if not live:
        return
    key = guild.id, uid, rid, session
    async with aiosqlite.connect(database.DB_PATH) as db:
        await db.execute('BEGIN IMMEDIATE')
        rewards, auto_remove = await _config(db, guild.id)
        member = current_member(guild, uid, session)
        if not member or rid not in rewards or await _latest(db, *key[:3]) != (session, 'pending'):
            return
        if await conflicts_with_mvp(db, guild.id, rid):
            warn((guild.id, rid, 'mvp'), f"guild={guild.id} role={rid} conflicts with exclusive MVP role")
            return
        level, confirmed = await resolve_effective_booster_level(guild.id, uid, member=member, db=db)
        tier = rewards[rid]
        rest_level, rest_known = _booster_level_for(live)
        if level < tier or (tier > 1 and not confirmed) or (rest_known and rest_level < tier):
            return
        if holds(live, rid) or holds(member, rid):
            await _store(db, key, 'delivered')
            await db.commit()
            return
        stamp = await _store(db, key, 'in_flight')
        await db.commit()
        authorized = await _claim_current(db, key, 'in_flight', stamp, (rewards, auto_remove))

    member = current_member(guild, uid, session)
    role = assignable(guild, rid)
    live_level, known = _booster_level_for(member)
    if not authorized or not member or not role or (known and live_level < tier):
        await _finish(key, 'in_flight', stamp, 'pending')  # no request was sent
        return
    if holds(member, rid):
        await _finish(key, 'in_flight', stamp, 'delivered')
        return
    try:
        await member.add_roles(role, reason="Server boost reward")
    except Exception as exc:
        print(f"[BOOST] guild={guild.id} user={uid} role={rid} grant failed: {type(exc).__name__}: {exc}")
        if not _ambiguous(exc, member=member, role=role):
            await _finish(key, 'in_flight', stamp, 'pending')
            return
        observed = await _verify(guild, uid, rid, True)
        if not observed or not holds(observed, rid):
            warn(key, f"guild={guild.id} user={uid} role={rid} uncertain delivery; verify manually")
            return
    # A successful Discord response confirms delivery even if the role is
    # already gone by the next read. A concurrent suppression wins the CAS.
    await _finish(key, 'in_flight', stamp, 'delivered')
    if auto_remove and current_member(guild, uid, None):
        await retire_locked(guild, uid, role, 'role', session=session, reward=True)


async def reconcile_inactive_locked(guild, uid, rid, session, status, stamp):
    """Resolve an interrupted or offline full unboost under the slot lock."""
    member = current_member(guild, uid, None)
    if not member:
        return
    key = guild.id, uid, rid, session
    if not holds(member, rid):
        if status != 'in_flight':
            # Close a satisfied obligation. A future manual grant to this
            # non-booster is not part of the old delivery.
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
    entitlement() is INELIGIBLE; UNKNOWN keeps the role.
    """
    rid = role.id
    expected = session if required_level else None
    member = current_member(guild, uid, expected)
    if not member or not holds(member, rid) or not assignable(guild, rid):
        return
    # Only a full unboost retires the whole family. On a tier drop a
    # lower-tier colour (or reward) can still justify this same role ID.
    # Every Booster slot is already weighed by requirements() below.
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
            need, _ = await requirements(db, guild.id, rewards)
            required_level = min(required_level, need.get(rid, required_level))
            if await entitlement(db, guild, member, required_level) != INELIGIBLE:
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
