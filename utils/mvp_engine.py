"""MVP cycles: per-cycle scores, ranked winners, atomic idempotent payout.

Source of truth is the database (``mvp_cycle_state`` / ``mvp_cycle_scores`` /
``mvp_payouts`` / ``mvp_history``). Legacy holds use ``guild_settings_kv``.
The legacy daily ``mvp_scores`` table is not a live scoring source.
"""
from __future__ import annotations

import asyncio
import json
import weakref
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

import aiosqlite
import discord

from database import DB_PATH
from utils.mvp_roles import reconcile_mvp_role, resolve_member
from utils.permissions import check_bot_role_position
from utils.timezone import CAIRO_TZ, utc_to_cairo_str

MAX_RANKS = 10
MAX_REWARD = 1_000_000_000
MAX_WEIGHT = 1_000_000  # per-word / per-minute weight sanity cap
MAX_CYCLE_HOURS = 168
DEFAULTS = {
    "enabled": 1, "cycle_hours": 6, "mvp_role_id": None,
    "announce_channel_id": None, "chat_word_weight": 1.0,
    "voice_minute_weight": 2.0, "winner_ranks": 1, "rank_rewards": [],
    "min_activity_words": 0.0,
}


def parse_rank_rewards(raw, ranks: int) -> list[int]:
    """Coins per rank, padded/truncated to ``ranks`` entries (never negative)."""
    try:
        values = json.loads(raw) if isinstance(raw, str) else list(raw or [])
    except (TypeError, ValueError):
        values = []
    out = []
    for i in range(ranks):
        try:
            out.append(max(0, min(MAX_REWARD, int(values[i]))))
        except (IndexError, TypeError, ValueError):
            out.append(0)
    return out


async def get_config(guild_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        return await _read_config(db, guild_id)


async def _read_config(db, guild_id):
    cfg = dict(DEFAULTS)
    cursor = await db.execute("SELECT * FROM mvp_config WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    if row:
        cfg.update(dict(zip([d[0] for d in cursor.description], row)))
    ranks = max(1, min(MAX_RANKS, int(cfg.get("winner_ranks") or 1)))
    cfg["winner_ranks"] = ranks
    cfg["rank_rewards"] = parse_rank_rewards(cfg.get("rank_rewards"), ranks)
    cfg["cycle_hours"] = max(1, int(cfg.get("cycle_hours") or 6))
    cfg["min_activity_words"] = max(0.0, float(cfg.get("min_activity_words") or 0))
    cfg["chat_word_weight"] = float(cfg.get("chat_word_weight") or 0)
    cfg["voice_minute_weight"] = float(cfg.get("voice_minute_weight") or 0)
    return cfg


def threshold_points(cfg: dict) -> float:
    """Words x this guild's chat_word_weight (0 = disabled)."""
    return cfg["min_activity_words"] * cfg["chat_word_weight"]


def threshold_voice_minutes(cfg: dict) -> float | None:
    """The same threshold expressed in voice minutes (for the dashboard)."""
    if cfg["voice_minute_weight"] <= 0:
        return None
    return threshold_points(cfg) / cfg["voice_minute_weight"]


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# Use a local, not UTC, epoch. Durations which do not divide 24 must also
# continue across midnight. A missing midnight maps to Cairo's first valid
# instant; a repeated hour belongs to one interval (fold=0).
_ANCHOR = datetime(2000, 1, 1)


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def cycle_bounds(instant: datetime, hours: int) -> tuple[datetime, datetime]:
    """Half-open Cairo wall-clock interval, returned as UTC instants.

    An early force can shorten one interval, never shift the grid. A delayed
    settlement must not delay the *scoring* boundary.
    """
    instant = _utc(instant)
    wall = instant.astimezone(CAIRO_TZ).replace(tzinfo=None)
    step = timedelta(hours=hours)
    floor = _ANCHOR + ((wall - _ANCHOR) // step) * step
    start = floor.replace(tzinfo=CAIRO_TZ, fold=0).astimezone(timezone.utc)
    end = (floor + step).replace(tzinfo=CAIRO_TZ, fold=0).astimezone(timezone.utc)
    return start, end


_CURSOR = "SELECT cycle_start, cycle_hours FROM mvp_cycle_state WHERE guild_id=?"


def _active_key(opened, hours, now):
    # Keep the exact stored key for a legacy or shortened (forced) interval.
    start, _ = cycle_bounds(now, hours)
    return opened if start <= _parse(opened) else _iso(start)


def _rank_score(score):
    # SQLite ROUND uses a different rule for halfway cases. The board and
    # payouts must agree on ties, even with fractional chat/voice weights.
    return round(float(score), 6)


async def active_scores(db, guild_id: int, *, now=None, limit=20, count_only=False):
    """Shared live leaderboard. Never open/settle a period from a dashboard read."""
    if not db.in_transaction:
        await db.execute("BEGIN")  # read snapshot, released when the caller closes db
    cursor = await (await db.execute(_CURSOR, (guild_id,))).fetchone()
    now = _utc(now)
    if not cursor or now < _parse(cursor[0]):
        return 0 if count_only else []
    key = _active_key(*cursor, now)
    if await _needs_review(db, guild_id, key, cursor[1]):
        return 0 if count_only else []
    where = " FROM mvp_cycle_scores WHERE guild_id=? AND cycle_start=?"
    if count_only:
        return (await (await db.execute("SELECT COUNT(*)" + where, (guild_id, key))).fetchone())[0]
    await db.create_function('mvp_rank_score', 1, _rank_score, deterministic=True)
    return await (await db.execute(
        "SELECT user_id, message_score, voice_minutes, total_score, "
        "DENSE_RANK() OVER (ORDER BY mvp_rank_score(total_score) DESC)" + where +
        " ORDER BY 5, last_activity_at, user_id LIMIT ?", (guild_id, key, limit))).fetchall()


# SQLite can revalidate committed scores but cannot see an observed event
# still waiting for its activity_stats write, listener, config or write lock.
# Carry that observation through discord.py's task handoff. The weak set
# doesn't pin a dispatch with no listeners (e.g. during extension reload).
class _Observation:
    def __init__(self, guild_id, at):
        self.guild_id = guild_id
        self.at = _utc(at)


_pending = weakref.WeakSet()
_dispatched = ContextVar('mvp_observation', default=None)


@asynccontextmanager
async def pending_activity(guild_id, at, *, dispatch=False):
    observation = None if dispatch else _dispatched.get()
    if observation is None:
        observation = _Observation(guild_id, at)
        _pending.add(observation)
    if dispatch:
        token = _dispatched.set(observation)
    try:
        yield
    finally:
        if dispatch:
            _dispatched.reset(token)  # scheduled listeners retain their copy
        else:
            _pending.discard(observation)


def _earliest_pending(guild_id, before):
    # A voice sweep observes all guilds together before its first await.
    return min((p.at for p in _pending if p.guild_id in (None, guild_id)
                and p.at < before), default=before)


async def _open_cycle(db, guild_id: int, cycle_hours: int, now: datetime) -> tuple[str, int]:
    row = await (await db.execute(_CURSOR, (guild_id,))).fetchone()
    if row:
        return row
    hours = max(1, int(cycle_hours))
    start, _ = cycle_bounds(_earliest_pending(guild_id, now), hours)
    await db.execute(
        "INSERT OR IGNORE INTO mvp_cycle_state (guild_id, cycle_start, cycle_hours) "
        "VALUES (?,?,?)", (guild_id, _iso(start), hours))
    return await (await db.execute(_CURSOR, (guild_id,))).fetchone()


# An early force has no pre-existing grid boundary. Hold writers while that
# cut is being prepared, but never keep SQLite open for Discord calls. The
# database snapshot check is still required for other tasks and config saves.
_cut_locks = weakref.WeakValueDictionary()

# Only the one gateway writes scores. Validate an inherited key once before
# appending; subsequent gateway writes can only be inside its own interval.
# Never use this optimization for reads or payments. At most one key/guild.
_write_keys = {}


def _cut_lock(guild_id: int) -> asyncio.Lock:
    return _cut_locks.setdefault(guild_id, asyncio.Lock())


async def record_activity(guild_id: int, user_id: int, *, message_score: float = 0.0,
                          voice_minutes: float = 0.0, voice_score: float = 0.0,
                          now: datetime | None = None, cycle_hours: int = 6) -> bool:
    """Credit the event's own period without advancing the settlement cursor."""
    now = _utc(now)
    async with (pending_activity(guild_id, now), _cut_lock(guild_id),
                aiosqlite.connect(DB_PATH) as db):
        await db.execute("BEGIN IMMEDIATE")
        opened, hours = await _open_cycle(db, guild_id, cycle_hours, now)
        if now < _parse(opened):
            await db.rollback()
            print(f"[MVP] late event for closed cycle guild={guild_id} user={user_id}")
            return False
        key = _active_key(opened, hours, now)
        if _write_keys.get(guild_id) != (DB_PATH, key, hours):
            if await _needs_review(db, guild_id, key, hours):
                await db.rollback()
                print(f"[MVP] guild={guild_id} legacy key={key} requires review; not appending")
                return False
            if key == opened:
                await _mark_initial_key(db, guild_id)
        await db.execute("""
            INSERT INTO mvp_cycle_scores
                (guild_id, cycle_start, user_id, message_score, voice_minutes,
                 total_score, last_activity_at)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(guild_id, cycle_start, user_id) DO UPDATE SET
                message_score = message_score + excluded.message_score,
                voice_minutes = voice_minutes + excluded.voice_minutes,
                total_score = total_score + excluded.total_score,
                last_activity_at = MAX(COALESCE(last_activity_at, ''), excluded.last_activity_at)
        """, (guild_id, key, user_id, message_score, voice_minutes,
              message_score + voice_score, _iso(now)))
        await db.commit()
        _write_keys[guild_id] = (DB_PATH, key, hours)
        return True


def rank_winners(rows, ranks: int, min_points: float, is_member) -> list[dict]:
    """Dense-ranked winners. ``rows`` = (user_id, total_score, last_activity_at).

    Members below the activity threshold or no longer in the guild are removed
    BEFORE ranking, so the next eligible member moves up. Equal scores share a
    rank; every tied member is a winner. ``ranks`` counts ranks, not people.
    """
    eligible = [
        (uid, _rank_score(score), last)
        for uid, score, last in rows
        if float(score) > 0
        and (min_points <= 0 or float(score) >= min_points)
        and is_member(uid)
    ]
    eligible.sort(key=lambda r: (-r[1], r[2] or "", r[0]))
    winners, rank, previous = [], 0, None
    for uid, score, last in eligible:
        if score != previous:
            rank += 1
            previous = score
        if rank > ranks:
            break
        winners.append({"rank": rank, "user_id": uid, "score": score})
    return winners


async def _resolve_winners(guild, rows, cfg):
    # Resolve only contenders (including ties). A transient lookup failure
    # cannot promote the next person into a paid rank.
    members, absent, cached = {}, set(), {}
    while True:
        winners = rank_winners(rows, cfg['winner_ranks'], threshold_points(cfg),
                               lambda uid: uid not in absent)
        for winner in winners:
            uid = winner['user_id']
            if uid not in members:
                cached[uid] = guild.get_member(uid)
                member = await resolve_member(guild, uid)
                if member is None:
                    absent.add(uid)
                    continue
                members[uid] = member
        if all(w['user_id'] in members for w in winners):
            return winners, members, cached


async def _score_snapshot(db, guild_id, start):
    return await (await db.execute(
        "SELECT user_id, total_score, last_activity_at FROM mvp_cycle_scores "
        "WHERE guild_id=? AND cycle_start=? ORDER BY user_id", (guild_id, start))).fetchall()


_HOLD = 'mvp:legacy-hold:'


async def _mark_initial_key(db, guild_id):
    """Attest the first clean open key until there is a real checkpoint.

    Only in the transaction writing a verified key or moving past a hold.
    A later score queued ahead of rollover must NOT certify the older key.
    """
    await db.execute("""
        INSERT INTO guild_settings_kv(guild_id,key,value)
        SELECT guild_id,'mvp:initial-key',cycle_start FROM mvp_cycle_state
        WHERE guild_id=? AND last_settled_end IS NULL
        ON CONFLICT(guild_id,key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
        WHERE guild_settings_kv.value IS NOT excluded.value
    """, (guild_id,))


async def _needs_review(db, guild_id, key, hours, rows=None):
    """One bad aggregate makes the *whole ranking* unprovable.

    Compare with the stored grid, NOT a proposed early force. The old
    writer kept only a total and a last timestamp. Never infer a split,
    promote a runner-up or reinterpret a held key after a config change.
    """
    if await (await db.execute(
            "SELECT 1 FROM guild_settings_kv WHERE guild_id=? AND key=?",
            (guild_id, _HOLD + key))).fetchone():
        return True
    start = _parse(key)
    _, boundary = cycle_bounds(start, hours)
    if rows is None:
        rows = await _score_snapshot(db, guild_id, key)
    if not rows:
        return False
    try:
        if any(not (start <= _parse(last) < boundary) for _, _, last in rows):
            return True
    except (TypeError, ValueError, OverflowError):  # missing or unreadable timestamp
        return True
    # The rolling writer could overwrite a post-cut timestamp with an
    # earlier one. It only wrote to the cursor itself, never future keys,
    # and had no last_settled_end. Don't trust its populated open key just
    # because all remaining timestamps look plausible (even on the grid).
    return await (await db.execute("""
        SELECT 1 FROM mvp_cycle_state s
        WHERE guild_id=? AND cycle_start=? AND last_settled_end IS NULL
          AND NOT EXISTS (SELECT 1 FROM guild_settings_kv
                          WHERE guild_id=s.guild_id AND key='mvp:initial-key' AND value=s.cycle_start)
    """, (guild_id, key))).fetchone() is not None


async def settle_cycle(bot, guild, *, now: datetime | None = None,
                       force: bool = False) -> dict | None:
    """Settle at most one real period. Never replay payouts to repair Discord."""
    if getattr(guild, 'unavailable', False) is True:
        print(f"[MVP] guild={guild.id} unavailable; deferring settlement")
        return None
    now = _utc(now)
    cfg = await get_config(guild.id)
    if not cfg.get('enabled', 1):
        return None
    async with aiosqlite.connect(DB_PATH) as db:
        opened, hours = await _open_cycle(db, guild.id, cfg['cycle_hours'], now)
        await db.commit()
    start = _parse(opened)
    _, end = cycle_bounds(start, hours)
    if now <= start or (now < end and not force):
        return None
    cutoff = min(end, now)
    if _earliest_pending(guild.id, cutoff) < cutoff:
        return None
    # An overdue force closes the due period, not also its successor.
    if now < end:
        async with _cut_lock(guild.id):
            result = await _commit_cycle(bot, guild, cfg, opened, hours, now, now)
    else:
        result = await _commit_cycle(bot, guild, cfg, opened, hours, end, now)
    if result:
        try:
            await reconcile_mvp_role(guild)
        except Exception as exc:
            print(f"[MVP] guild={guild.id} role reconciliation unresolved: {exc}")
        if result["winners"]:
            try:
                await _announce(guild, cfg, result)
            except Exception as exc:
                # Only the transaction winner attempts the send. Never replay
                # an ambiguous Discord send from the reconciliation loop.
                print(f"[MVP] announcement failed guild={guild.id}: {type(exc).__name__}: {exc}")
    return result


async def _commit_cycle(bot, guild, cfg, opened, hours, end, now):
    from utils.reward_engine import give_reward, resolve_earn_multiplier
    from utils.formatters import snapshot_user

    async with aiosqlite.connect(DB_PATH) as db:
        rows = await _score_snapshot(db, guild.id, opened)
        hold = await _needs_review(db, guild.id, opened, hours, rows)
    if hold:
        if end < cycle_bounds(_parse(opened), hours)[1]:
            return None  # never move past a future grid boundary on early force
        winners, members, cached = [], {}, {}
    else:
        if any(_parse(last) >= end for _, _, last in rows):
            # A competing writer beat an early force, not a mixed grid key.
            return None
        winners, members, cached = await _resolve_winners(guild, rows, cfg)
    rewards = cfg['rank_rewards']
    multipliers = {}
    for w in winners:
        if rewards[w['rank'] - 1] > 0:
            uid = w['user_id']
            multipliers[uid] = await resolve_earn_multiplier(
                bot, guild.id, uid, 'balance', member=members[uid])

    end_iso = _iso(end)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            current = await (await db.execute(_CURSOR, (guild.id,))).fetchone()
            if current != (opened, hours):
                await db.rollback()  # lost to the scheduler or another force
                return None
            if (await _score_snapshot(db, guild.id, opened) != rows
                    or await _needs_review(db, guild.id, opened, hours, rows) != hold
                    or await _read_config(db, guild.id) != cfg
                    or getattr(guild, 'unavailable', False) is True):
                await db.rollback()
                print(f"[MVP] guild={guild.id} snapshot changed; retry settlement")
                return None

            # A regressed/partially restored cursor must not pay this end a
            # second time under a different rank or a different winner list.
            if await (await db.execute(
                    "SELECT 1 FROM mvp_payouts WHERE guild_id=?1 AND cycle_end=?2 "
                    "UNION ALL SELECT 1 FROM mvp_history WHERE guild_id=?1 AND cycle_end=?2 LIMIT 1",
                    (guild.id, end_iso))).fetchone():
                raise RuntimeError(f"MVP result already recorded for {guild.id} at {end_iso}")

            # Later activity may already exist while this payout was blocked.
            # Don't skip a populated period, or invent records for empty gaps.
            live_start, _ = cycle_bounds(now, hours)
            first, last, newest_activity = await (await db.execute(
                "SELECT MIN(cycle_start), MAX(cycle_start), MAX(last_activity_at) FROM mvp_cycle_scores "
                "WHERE guild_id=? AND cycle_start>=?", (guild.id, end_iso))).fetchone()
            # Change durations at rollover. A backlog already partitioned on
            # the old grid must be drained before changing that grid.
            next_hours = cfg['cycle_hours']
            if first:
                next_start = max(end, min(live_start, _parse(first)))
                # A slow pass can even see a first score *after* its captured
                # `now`. Changing the grid must never strand such a key.
                try:
                    newest = max(now, _parse(newest_activity)) if newest_activity else now
                except (TypeError, ValueError, OverflowError):
                    next_hours, newest = hours, now  # examine the bad key on its own turn
                if (next_start < live_start or _parse(last) != next_start
                        or cycle_bounds(next_start, next_hours)[1] <= newest
                        or (next_hours != hours and await _needs_review(db, guild.id, first, hours))):
                    next_hours = hours
            else:
                next_start = max(end, cycle_bounds(now, next_hours)[0])
            _, next_end = cycle_bounds(next_start, next_hours)

            for w in winners:
                uid, rank = w['user_id'], w['rank']
                base = rewards[rank - 1]
                cursor = await db.execute(
                    "INSERT OR IGNORE INTO mvp_payouts "
                    "(guild_id, cycle_end, rank, user_id, coins_base) VALUES (?,?,?,?,?)",
                    (guild.id, end_iso, rank, uid, base))
                if cursor.rowcount == 0:
                    # A committed payout cannot normally coexist with the old
                    # cursor. Don't fabricate a fresh result from a partial DB.
                    raise RuntimeError(f"MVP payout already recorded for {uid} at {end_iso}")
                credited = 0
                if base > 0:
                    res = await give_reward(
                        bot, guild.id, uid, "coins", base, reason=f"MVP rank {rank}",
                        source="mvp", db=db, _mvp_multiplier=multipliers[uid])
                    if not res.get('success'):
                        raise RuntimeError(f"MVP reward failed for {uid}: {res.get('error')}")
                    credited = int(res['amount'])
                    await db.execute(
                        "UPDATE mvp_payouts SET coins_credited=? "
                        "WHERE guild_id=? AND cycle_end=? AND rank=? AND user_id=?",
                        (credited, guild.id, end_iso, rank, uid))
                w['coins_credited'] = credited
                name = snapshot_user(members[uid])['display_name']
                await db.execute(
                    "INSERT INTO mvp_history (guild_id, user_id, user_display_name, "
                    "cycle_start, cycle_end, score, rank) VALUES (?,?,?,?,?,?,?)",
                    (guild.id, uid, name, opened, end_iso, w['score'], rank))
            checkpoint = end_iso
            if hold:
                # This is a cursor move, NOT an empty settlement. Preserve the
                # prior checkpoint (including current_award's exact legacy
                # history match), never manufacture one for this boundary.
                checkpoint = (await (await db.execute("""
                    SELECT COALESCE(last_settled_end, (SELECT cycle_end FROM mvp_history
                        WHERE guild_id=?1 AND cycle_end=?2 LIMIT 1))
                    FROM mvp_cycle_state WHERE guild_id=?1
                """, (guild.id, opened))).fetchone())[0]
                await db.execute("""
                    INSERT INTO guild_settings_kv(guild_id,key,value) VALUES (?,?,?)
                    ON CONFLICT(guild_id,key) DO NOTHING
                """, (guild.id, _HOLD + opened, end_iso))
            await db.execute(
                "UPDATE mvp_cycle_state SET cycle_start=?, cycle_hours=?, last_settled_end=? "
                "WHERE guild_id=?", (_iso(next_start), next_hours, checkpoint, guild.id))
            if hold and checkpoint is None:
                await _mark_initial_key(db, guild.id)
            # Last check before submitting COMMIT. A pre-cut writer queued
            # behind BEGIN IMMEDIATE must run first, even in a skipped gap.
            # A contender may also have left/rejoined during the multiplier
            # lookup. A stable cache miss with a successful REST read is fine.
            if (_earliest_pending(guild.id, next_start) < next_start
                    or getattr(guild, 'unavailable', False) is True
                    or any(guild.get_member(uid) is not was for uid, was in cached.items())):
                await db.rollback()
                print(f"[MVP] guild={guild.id} activity or membership changed; retry settlement")
                return None
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
    if hold:
        print(f"[MVP] guild={guild.id} legacy key={opened} boundary={end_iso} preserved "
              f"for manual review, no settlement; next={_iso(next_start)}")
        return None
    return {'guild_id': guild.id, 'cycle_start': opened, 'cycle_end': end_iso,
            'winners': winners, 'cycle_hours': hours, 'next_end': _iso(next_end),
            'overdue': next_end <= now}


async def _announce(guild, cfg, settled) -> None:
    winners = settled["winners"]
    role_id = cfg.get("mvp_role_id")
    role = guild.get_role(int(role_id)) if role_id else None
    if role and not check_bot_role_position(guild, role)[0]:
        role = None
    channel_id = cfg.get("announce_channel_id")
    channel = guild.get_channel(int(channel_id)) if channel_id else None
    if channel is None:
        print(f"[MVP] guild={guild.id}: no announcement channel available")
        return
    lines = [f"{w['rank']}- <@{w['user_id']}>" for w in winners]
    embed = discord.Embed(title="🏆 MVP Winners", description="\n".join(lines),
                          color=0xFFD700)
    embed.set_footer(text=f"Next boundary: {utc_to_cairo_str(settled['next_end'])} Cairo")
    content = f"<@&{int(role_id)}>" if role is not None else None
    mentions = discord.AllowedMentions(
        everyone=False, users=False,
        roles=[discord.Object(id=int(role_id))] if role is not None else False)
    await channel.send(content=content, embed=embed, allowed_mentions=mentions)
