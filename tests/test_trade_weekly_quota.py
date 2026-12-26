"""/trade weekly quota: 4 trades per Cairo calendar week.

Approved policy, and what this file pins down:

- A member may complete at most WEEKLY_TRADE_LIMIT (4) trades in one week.
- The week is a *Cairo* calendar week: Saturday 00:00 Cairo -> next
  Saturday 00:00 Cairo. It is the same for everyone, and unused trades do
  not carry over (a member who spends 2 this week still gets 4 next week,
  a member who spends 0 this week does not get 8 next week).
- The quota is per member and shared across the whole guild: it does not
  matter who the partner is.
- A trade spends its slot when it SETTLES, so the check happens twice —
  once at session open (a slot is reserved for the open session) and once
  inside execute_trade's BEGIN IMMEDIATE, where counting and settling are
  one operation.

Coverage map:
  A. Cairo week boundaries, including both DST transitions
  B. trade_history counting (boundary instants, legacy CURRENT_TIMESTAMP)
  C. /trade gate: settled count, open-session reservations, partners,
     concurrent invocations
  D. settlement-time enforcement in execute_trade (no money moves, no
     history row, previous week does not count, one row per trade)
  E. failed initial send releases the pair lock
  F. dashboard ?limit validation and corrupt history rows

Scratch DB only (DATABASE_PATH below); nothing here touches a real one.

    python -m pytest tests/test_trade_weekly_quota.py
"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("OWNER_ID", "704453350384730237")
os.environ.setdefault(
    "DATABASE_PATH",
    os.path.join(tempfile.gettempdir(), "nilive-trade-weekly-quota-scratch.db")
)

import aiosqlite  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402

import database  # noqa: E402
from cogs import trade  # noqa: E402
from utils import trade_engine  # noqa: E402
from utils.timezone import CAIRO_TZ, cairo_week_bounds  # noqa: E402

GUILD_ID = 777001
OTHER_GUILD = 777002


# ═══════════════════════════════════════════════════════════════════════
# Doubles
# ═══════════════════════════════════════════════════════════════════════
def member(user_id, *, days_in_server=30):
    return SimpleNamespace(
        id=user_id, mention=f"<@{user_id}>", bot=False,
        joined_at=datetime.now(timezone.utc) - timedelta(days=days_in_server),
        display_name=f"User{user_id}")


class FakeResponse:
    def __init__(self, fail_send=False):
        self.sent = []
        self.fail_send = fail_send
        self.attempts = 0
        self.deferred = False

    async def send_message(self, content=None, *, ephemeral=False, embed=None,
                           view=None):
        self.attempts += 1
        # Fail only the FIRST send: the fallback notice is a second send on
        # the same response and must still go out.
        if self.fail_send and self.attempts == 1:
            raise RuntimeError("simulated send failure")
        self.sent.append({"content": content, "ephemeral": ephemeral})

    async def defer(self, *, ephemeral=False, thinking=False):
        self.deferred = True

    def is_done(self):
        return self.deferred


class FakeInteraction:
    def __init__(self, user, guild_id=GUILD_ID, fail_send=False, done=True):
        self.user = user
        self.guild_id = guild_id
        self.guild = SimpleNamespace(id=guild_id)
        self.response = FakeResponse(fail_send=fail_send)
        if done:
            self.response.deferred = True
        self.followup = SimpleNamespace(sent=[], send=self._followup_send)

    async def _followup_send(self, message, *, ephemeral=False):
        self.followup.sent.append(message)

    async def original_response(self):
        return SimpleNamespace(id=1, edit=self._edit)

    async def _edit(self, **kwargs):
        return None


class FakeMessage:
    def __init__(self):
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


# ═══════════════════════════════════════════════════════════════════════
# Fixtures
# ═══════════════════════════════════════════════════════════════════════
_db_ready = False


@pytest_asyncio.fixture(autouse=True)
async def scratch_db():
    """Full schema once, and this module's guild rows wiped per test."""
    global _db_ready
    if not _db_ready:
        await database.init_db()
        await trade_engine.ensure_trade_table()
        _db_ready = True
    async with aiosqlite.connect(trade_engine.DB_PATH) as db:
        await db.execute("DELETE FROM trade_history WHERE guild_id IN (?, ?)",
                         (GUILD_ID, OTHER_GUILD))
        await db.execute("DELETE FROM economy WHERE guild_id IN (?, ?)",
                         (GUILD_ID, OTHER_GUILD))
        await db.execute(
            "DELETE FROM transaction_ledger WHERE guild_id IN (?, ?)",
            (GUILD_ID, OTHER_GUILD))
        await db.commit()
    yield


@pytest.fixture(autouse=True)
def clean_active_trades():
    trade._active_trades.clear()
    yield
    trade._active_trades.clear()


@pytest.fixture(autouse=True)
def isolated_currency(monkeypatch):
    monkeypatch.setattr(
        trade, "get_currency_config",
        AsyncMock(return_value={
            "coins": {"key": "balance", "name": "Coins", "emoji": "🪙"},
            "diamonds": {"key": "diamonds", "name": "Diamonds", "emoji": "💎"},
        }))


async def _insert_trade(user_a, user_b, created_at, guild_id=GUILD_ID):
    async with aiosqlite.connect(trade_engine.DB_PATH) as db:
        await db.execute(
            "INSERT INTO trade_history (guild_id, user_a, user_b, offer_a,"
            " offer_b, created_at) VALUES (?, ?, ?, '{}', '{}', ?)",
            (guild_id, user_a, user_b, created_at))
        await db.commit()


async def _history_count(guild_id=GUILD_ID):
    async with aiosqlite.connect(trade_engine.DB_PATH) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM trade_history WHERE guild_id=?", (guild_id,))
        return (await cur.fetchone())[0]


async def _set_balance(user_id, coins, gems=0, guild_id=GUILD_ID):
    async with aiosqlite.connect(trade_engine.DB_PATH) as db:
        await db.execute(
            "INSERT INTO economy (guild_id, user_id, balance, diamonds)"
            " VALUES (?, ?, ?, ?) ON CONFLICT(guild_id, user_id) DO UPDATE"
            " SET balance=excluded.balance, diamonds=excluded.diamonds",
            (guild_id, user_id, coins, gems))
        await db.commit()


async def _balance(user_id, guild_id=GUILD_ID):
    async with aiosqlite.connect(trade_engine.DB_PATH) as db:
        cur = await db.execute(
            "SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
            (guild_id, user_id))
        row = await cur.fetchone()
        return row[0] if row else 0


# ═══════════════════════════════════════════════════════════════════════
# A. Cairo week boundaries
# ═══════════════════════════════════════════════════════════════════════
def _cairo(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=CAIRO_TZ)


def test_week_runs_from_saturday_midnight_cairo_to_the_next_one():
    # Friday 25 Dec 2026, midday in Cairo (UTC+2 in December).
    start, end = cairo_week_bounds(_cairo(2026, 12, 25, 12, 0))
    assert start.astimezone(CAIRO_TZ) == _cairo(2026, 12, 19)
    assert end.astimezone(CAIRO_TZ) == _cairo(2026, 12, 26)
    assert start.astimezone(CAIRO_TZ).weekday() == 5  # Saturday
    # Cairo midnight is 22:00Z outside DST.
    assert start == datetime(2026, 12, 18, 22, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 12, 25, 22, 0, tzinfo=timezone.utc)


def test_friday_night_belongs_to_the_old_week_and_saturday_starts_the_new_one():
    friday_late, _ = cairo_week_bounds(_cairo(2026, 12, 25, 23, 59))
    saturday, _ = cairo_week_bounds(_cairo(2026, 12, 26, 0, 0))
    assert friday_late.astimezone(CAIRO_TZ) == _cairo(2026, 12, 19)
    assert saturday.astimezone(CAIRO_TZ) == _cairo(2026, 12, 26)
    assert saturday > friday_late


def test_dst_weeks_are_the_cairo_calendar_week_not_a_fixed_168_hours():
    # Egypt starts DST on the last Friday of April (2026-04-24) and ends it
    # on the last Thursday of October (2026-10-29). A week that straddles a
    # transition is 167h / 169h, not 168h — and both edges are still Cairo
    # midnight on a Saturday.
    spring_start, spring_end = cairo_week_bounds(_cairo(2026, 4, 18, 12, 0))
    assert spring_end - spring_start == timedelta(hours=167)
    autumn_start, autumn_end = cairo_week_bounds(_cairo(2026, 10, 24, 12, 0))
    assert autumn_end - autumn_start == timedelta(hours=169)
    for start, end in ((spring_start, spring_end), (autumn_start, autumn_end)):
        assert start.astimezone(CAIRO_TZ).weekday() == 5
        assert end.astimezone(CAIRO_TZ).weekday() == 5
        assert start.astimezone(CAIRO_TZ).time() == datetime.min.time()
        assert end.astimezone(CAIRO_TZ).time() == datetime.min.time()


def test_week_window_is_stable_across_the_whole_week():
    start, end = cairo_week_bounds(_cairo(2026, 12, 25, 12, 0))
    for offset in range(0, 7 * 24, 3):
        moment = start + timedelta(hours=offset)
        assert cairo_week_bounds(moment) == (start, end)


# ═══════════════════════════════════════════════════════════════════════
# B. Counting trade_history rows inside a week
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_count_includes_the_start_and_excludes_the_end_instant():
    start, end = cairo_week_bounds(_cairo(2026, 12, 25, 12, 0))
    member_id = 5001
    await _insert_trade(member_id, 9001, start.isoformat())            # counted
    await _insert_trade(member_id, 9001, end.isoformat())              # next week
    await _insert_trade(member_id, 9001,
                        (start - timedelta(seconds=1)).isoformat())    # last week
    await _insert_trade(member_id, 9001,
                        (end - timedelta(seconds=1)).isoformat())      # counted
    assert await trade_engine.count_week_trades(
        GUILD_ID, member_id, now=_cairo(2026, 12, 25, 12, 0)) == 2


@pytest.mark.asyncio
async def test_legacy_timestamp_row_inside_the_week_is_counted():
    """trade_history holds two timestamp shapes.

    This module writes ``datetime.now(timezone.utc).isoformat()``
    ("...T10:00:00+00:00"); older rows carry SQLite's CURRENT_TIMESTAMP
    text ("... 10:00:00"). Compared as plain text the space separator sorts
    before "T", so the old ``created_at >= datetime('now', ...)`` comparison
    silently ignored a legacy row that falls on the same calendar day as the
    week's start bound (a trade right after the Saturday reset). The
    julianday() comparison parses both shapes to the same instant.
    """
    start, _ = cairo_week_bounds(_cairo(2026, 12, 25, 12, 0))
    inside = (start + timedelta(hours=1)).astimezone(timezone.utc)
    member_id = 5002
    await _insert_trade(member_id, 9001, inside.strftime("%Y-%m-%d %H:%M:%S"))
    assert start < inside                   # inside the week, same date as start
    assert await trade_engine.count_week_trades(
        GUILD_ID, member_id, now=_cairo(2026, 12, 25, 12, 0)) == 1


@pytest.mark.asyncio
async def test_legacy_timestamp_row_after_the_week_is_not_counted():
    """The mirror case: a legacy row just past the end bound shares the
    end's date, and text comparison would pull it into the closed week."""
    start, end = cairo_week_bounds(_cairo(2026, 12, 25, 12, 0))
    after = (end + timedelta(hours=1)).astimezone(timezone.utc)
    member_id = 5003
    await _insert_trade(member_id, 9001, after.strftime("%Y-%m-%d %H:%M:%S"))
    assert after > end
    assert await trade_engine.count_week_trades(
        GUILD_ID, member_id, now=_cairo(2026, 12, 25, 12, 0)) == 0
    # And it does count in the week it belongs to.
    later = after + timedelta(days=1)
    assert await trade_engine.count_week_trades(
        GUILD_ID, member_id, now=later) == 1


@pytest.mark.asyncio
async def test_count_is_per_member_per_guild_and_counts_both_slots():
    start, _ = cairo_week_bounds(_cairo(2026, 12, 25, 12, 0))
    at = (start + timedelta(days=2)).isoformat()
    await _insert_trade(6001, 9001, at)                 # 6001 as user_a
    await _insert_trade(9001, 6001, at)                 # 6001 as user_b
    await _insert_trade(9101, 9201, at)                 # unrelated pair
    await _insert_trade(6001, 9001, at, guild_id=OTHER_GUILD)
    assert await trade_engine.count_week_trades(
        GUILD_ID, 6001, now=_cairo(2026, 12, 25, 12, 0)) == 2
    assert await trade_engine.count_week_trades(
        GUILD_ID, 9001, now=_cairo(2026, 12, 25, 12, 0)) == 2
    assert await trade_engine.count_week_trades(
        GUILD_ID, 9201, now=_cairo(2026, 12, 25, 12, 0)) == 1


# ═══════════════════════════════════════════════════════════════════════
# C. The /trade gate
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_four_settled_trades_block_the_member(monkeypatch):
    initiator, target = member(11), member(22)
    interaction = FakeInteraction(initiator)

    async def fake_count(guild_id, user_id, now=None):
        return 4 if user_id == initiator.id else 0

    monkeypatch.setattr(trade, "count_week_trades", fake_count)
    await trade.Trade.trade.callback(trade.Trade(bot=None), interaction, target)

    sent = interaction.response.sent[-1]
    assert sent["ephemeral"] is True
    assert "weekly trade limit" in sent["content"]
    assert "4/4 completed this week" in sent["content"]
    assert "Saturday 00:00 Cairo" in sent["content"]
    assert initiator.mention in sent["content"]
    assert trade._active_trades == {}


@pytest.mark.asyncio
async def test_open_sessions_count_against_the_quota(monkeypatch):
    """A session the member is holding is a slot they have already claimed."""
    initiator, target, third = member(11), member(22), member(33)
    # One settled trade + one open session = 2 slots; with the fake count
    # below saying 3 settled, the open one must push it to the limit.
    other = trade.TradeSession(GUILD_ID, initiator, third)
    trade._active_trades[other.key()] = other

    async def fake_count(guild_id, user_id, now=None):
        return 3 if user_id == initiator.id else 0

    monkeypatch.setattr(trade, "count_week_trades", fake_count)
    interaction = FakeInteraction(initiator)
    await trade.Trade.trade.callback(trade.Trade(bot=None), interaction, target)

    sent = interaction.response.sent[-1]
    assert sent["ephemeral"] is True
    assert "3/4 completed this week and 1 open" in sent["content"]
    # The blocked attempt must not have added a second session.
    assert len(trade._active_trades) == 1


@pytest.mark.asyncio
async def test_quota_is_shared_across_partners():
    """The 5th partner of the week is blocked, whatever the offers are."""
    initiator = member(11)
    partners = [member(100 + i) for i in range(5)]
    for partner in partners[:4]:
        interaction = FakeInteraction(initiator)
        await trade.Trade.trade.callback(
            trade.Trade(bot=None), interaction, partner)
        assert interaction.response.sent[-1]["ephemeral"] is False
    assert len(trade._active_trades) == 4

    interaction = FakeInteraction(initiator)
    await trade.Trade.trade.callback(trade.Trade(bot=None), interaction, partners[4])
    assert interaction.response.sent[-1]["ephemeral"] is True
    assert "weekly trade limit" in interaction.response.sent[-1]["content"]
    assert len(trade._active_trades) == 4


@pytest.mark.asyncio
async def test_concurrent_invocations_cannot_overspend_the_quota():
    """Eight /trade opens at once: exactly four sessions, four refusals.

    The check and the reservation are one synchronous step after the last
    await, so nothing can interleave between "there is a free slot" and
    "this session holds it".
    """
    initiator = member(11)
    partners = [member(200 + i) for i in range(8)]

    async def open_trade(partner):
        interaction = FakeInteraction(initiator)
        await trade.Trade.trade.callback(
            trade.Trade(bot=None), interaction, partner)
        return interaction.response.sent[-1]

    results = await asyncio.gather(*(open_trade(p) for p in partners))
    opened = [r for r in results if r["ephemeral"] is False]
    refused = [r for r in results if r["ephemeral"] is True]
    assert len(opened) == trade.WEEKLY_TRADE_LIMIT
    assert len(refused) == 4
    assert all("weekly trade limit" in r["content"] for r in refused)
    assert len(trade._active_trades) == trade.WEEKLY_TRADE_LIMIT


@pytest.mark.asyncio
async def test_target_quota_still_blocks_even_when_the_initiator_is_free(monkeypatch):
    initiator, target = member(11), member(22)

    async def fake_count(guild_id, user_id, now=None):
        return 4 if user_id == target.id else 0

    monkeypatch.setattr(trade, "count_week_trades", fake_count)
    interaction = FakeInteraction(initiator)
    await trade.Trade.trade.callback(trade.Trade(bot=None), interaction, target)

    sent = interaction.response.sent[-1]
    assert sent["ephemeral"] is True
    assert target.mention in sent["content"]
    assert trade._active_trades == {}


# ═══════════════════════════════════════════════════════════════════════
# D. Settlement-time enforcement (execute_trade)
# ═══════════════════════════════════════════════════════════════════════
def _offer(coins):
    return {"coins": coins, "diamonds": 0, "items": {}}


@pytest.mark.asyncio
async def test_settlement_is_refused_once_the_week_is_spent():
    a, b = 7001, 7002
    await _set_balance(a, 1000)
    await _set_balance(b, 1000)
    start, _ = cairo_week_bounds(datetime.now(timezone.utc))
    at = (start + timedelta(days=1)).isoformat()
    for partner in (7101, 7102, 7103, 7104):
        await _insert_trade(a, partner, at)

    result = await trade_engine.execute_trade(
        GUILD_ID, a, _offer(100), b, _offer(1), weekly_quota=4)

    assert result["success"] is False
    assert result["quota"]["limit"] == 4
    assert [entry["user_id"] for entry in result["quota"]["blocked"]] == [a]
    assert result["quota"]["blocked"][0]["used"] == 4
    # Nothing may move and no receipt may be written for a refused trade.
    assert await _balance(a) == 1000
    assert await _balance(b) == 1000
    assert await _history_count() == 4


@pytest.mark.asyncio
async def test_quota_is_enforced_inside_the_transaction_not_by_the_caller():
    """The gate can be stale: a session held past the reset, or several
    sessions opened while under the limit. The engine must refuse on its
    own, counting at settlement time."""
    a, b = 7201, 7202
    await _set_balance(a, 1000)
    await _set_balance(b, 1000)
    start, _ = cairo_week_bounds(datetime.now(timezone.utc))
    at = (start + timedelta(days=2)).isoformat()
    for partner in (7301, 7302, 7303):
        await _insert_trade(a, partner, at)

    first = await trade_engine.execute_trade(
        GUILD_ID, a, _offer(100), b, _offer(1), weekly_quota=4)
    assert first["success"] is True
    # Exactly one row for this trade: an open session that settles is not
    # also counted from the in-flight side.
    assert await trade_engine.count_week_trades(GUILD_ID, a) == 4
    assert await _balance(a) == 901  # paid 100, received 1 back

    second = await trade_engine.execute_trade(
        GUILD_ID, a, _offer(100), b, _offer(1), weekly_quota=4,
        idempotency_key="second-attempt")
    assert second["success"] is False
    assert second["quota"]["blocked"][0]["user_id"] == a
    assert await _balance(a) == 901
    assert await _history_count() == 4


@pytest.mark.asyncio
async def test_previous_week_trades_do_not_reduce_this_week_quota():
    a, b = 7401, 7402
    await _set_balance(a, 1000)
    await _set_balance(b, 1000)
    start, _ = cairo_week_bounds(datetime.now(timezone.utc))
    last_week = (start - timedelta(days=1)).isoformat()
    for partner in (7501, 7502, 7503, 7504):
        await _insert_trade(a, partner, last_week)

    result = await trade_engine.execute_trade(
        GUILD_ID, a, _offer(100), b, _offer(1), weekly_quota=4)
    assert result["success"] is True, result
    assert await _balance(a) == 901  # paid 100, received 1 back
    assert await trade_engine.count_week_trades(GUILD_ID, a) == 1


@pytest.mark.asyncio
async def test_duplicate_settlement_is_not_refused_by_the_quota():
    """A retried settlement returns the original receipt: a replay is not a
    new trade, so it must not be counted or blocked."""
    a, b = 7601, 7602
    await _set_balance(a, 1000)
    await _set_balance(b, 1000)
    start, _ = cairo_week_bounds(datetime.now(timezone.utc))
    at = (start + timedelta(days=2)).isoformat()
    for partner in (7701, 7702, 7703):
        await _insert_trade(a, partner, at)

    first = await trade_engine.execute_trade(
        GUILD_ID, a, _offer(50), b, _offer(1),
        weekly_quota=4, idempotency_key="replay-key")
    assert first["success"] is True
    replay = await trade_engine.execute_trade(
        GUILD_ID, a, _offer(50), b, _offer(1),
        weekly_quota=4, idempotency_key="replay-key")
    assert replay["success"] is True
    assert replay.get("duplicate") is True
    assert replay["trade_id"] == first["trade_id"]
    assert await _balance(a) == 951  # paid 50, received 1 back, once


@pytest.mark.asyncio
async def test_without_a_quota_argument_the_engine_is_unchanged():
    """Non-/trade callers (and existing tests) keep the old contract."""
    a, b = 7801, 7802
    await _set_balance(a, 500)
    await _set_balance(b, 500)
    start, _ = cairo_week_bounds(datetime.now(timezone.utc))
    at = (start + timedelta(days=2)).isoformat()
    for partner in (7901, 7902, 7903, 7904, 7905):
        await _insert_trade(a, partner, at)

    result = await trade_engine.execute_trade(
        GUILD_ID, a, _offer(10), b, _offer(1))
    assert result["success"] is True
    assert await _balance(a) == 491  # unquoted: the engine still settles


# ═══════════════════════════════════════════════════════════════════════
# E. The page's settlement branch: quota refusal keeps the session open
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_settlement_passes_the_weekly_quota_to_the_engine(monkeypatch):
    a, b = member(8101), member(8102)
    session = trade.TradeSession(GUILD_ID, a, b)
    session.message = FakeMessage()
    trade._active_trades[session.key()] = session
    session.ready = {a.id}
    view = trade.TradeView(session, {
        "coins": {"key": "balance", "name": "Coins", "emoji": "🪙"},
        "diamonds": {"key": "diamonds", "name": "Diamonds", "emoji": "💎"},
    })

    seen = {}

    async def fake_execute(*args, **kwargs):
        seen.update(kwargs)
        return {"success": True, "trade_id": 99}

    monkeypatch.setattr(trade, "execute_trade", fake_execute)
    monkeypatch.setattr(view, "_complete_deferred_response", AsyncMock())
    monkeypatch.setattr(view, "_private_error", AsyncMock())

    interaction = FakeInteraction(b)
    await view.ready.callback(interaction)

    assert seen["weekly_quota"] == trade.WEEKLY_TRADE_LIMIT
    assert trade._active_trades == {}
    assert session.finished is True


@pytest.mark.asyncio
async def test_quota_refusal_keeps_the_offers_and_the_session_open(monkeypatch):
    a, b = member(8201), member(8202)
    session = trade.TradeSession(GUILD_ID, a, b)
    message = FakeMessage()
    session.message = message
    trade._active_trades[session.key()] = session
    session.ready = {a.id}
    view = trade.TradeView(session, {
        "coins": {"key": "balance", "name": "Coins", "emoji": "🪙"},
        "diamonds": {"key": "diamonds", "name": "Diamonds", "emoji": "💎"},
    })

    start, end = cairo_week_bounds(datetime.now(timezone.utc))

    async def fake_execute(*args, **kwargs):
        return {"success": False, "error": "Weekly trade limit reached",
                "quota": {"limit": 4,
                          "blocked": [{"user_id": a.id, "used": 4}],
                          "window_start": start.isoformat(),
                          "window_end": end.isoformat()}}

    monkeypatch.setattr(trade, "execute_trade", fake_execute)
    completion = AsyncMock()
    monkeypatch.setattr(view, "_complete_deferred_response", completion)
    monkeypatch.setattr(view, "_private_error", AsyncMock())

    interaction = FakeInteraction(b)
    await view.ready.callback(interaction)

    embed = message.edits[-1]["embed"]
    assert "Weekly trade limit" in embed.title
    assert f"<@{a.id}> (4/4)" in embed.description
    assert "still open" in embed.description
    # The session survives, both Ready flags are cleared, nothing was
    # marked finished, and the member is told nothing was exchanged.
    assert session.finished is False
    assert session.ready == set()
    assert trade._active_trades.get(session.key()) is session
    completion.assert_awaited()
    assert "nothing was exchanged" in completion.await_args[0][1].lower()


# ═══════════════════════════════════════════════════════════════════════
# F. Failed initial send releases the pair lock
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_failed_initial_send_does_not_leave_a_permanent_lock():
    initiator, target = member(9101), member(9102)
    interaction = FakeInteraction(initiator, fail_send=True, done=False)

    await trade.Trade.trade.callback(trade.Trade(bot=None), interaction, target)

    assert trade._active_trades == {}
    # The member gets a fallback notice instead of silence.
    assert interaction.response.sent[-1]["ephemeral"] is True
    assert "Could not open the trade" in interaction.response.sent[-1]["content"]

    # And the pair can try again immediately.
    retry_interaction = FakeInteraction(initiator)
    await trade.Trade.trade.callback(
        trade.Trade(bot=None), retry_interaction, target)
    assert len(trade._active_trades) == 1


@pytest.mark.asyncio
async def test_failed_send_does_not_burn_a_quota_slot():
    initiator, target = member(9201), member(9202)
    interaction = FakeInteraction(initiator, fail_send=True, done=False)
    await trade.Trade.trade.callback(trade.Trade(bot=None), interaction, target)
    assert trade._open_session_count(GUILD_ID, initiator.id) == 0


# ═══════════════════════════════════════════════════════════════════════
# G. Dashboard limit validation + corrupt history rows
# ═══════════════════════════════════════════════════════════════════════
def _call_trade_history_api(monkeypatch, query_string):
    """Run the real route body (auth decorator bypassed) and capture limit."""
    from flask import Flask
    from dashboard.api import trade as api_trade

    captured = {}

    async def fake_history(guild_id, user_id=None, limit=50):
        captured["limit"] = limit
        captured["guild_id"] = guild_id
        return []

    monkeypatch.setattr(api_trade, "get_session_guild_id", lambda: GUILD_ID)
    monkeypatch.setattr(api_trade, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setitem(
        sys.modules, "utils.trade_engine",
        SimpleNamespace(get_trade_history=fake_history,
                        **{k: v for k, v in vars(trade_engine).items()
                           if k != "get_trade_history"}))
    monkeypatch.setitem(
        sys.modules, "utils.discord_user_cache",
        SimpleNamespace(resolve_users=AsyncMock(return_value={})))

    app = Flask(__name__)
    with app.test_request_context(f"/?{query_string}"):
        api_trade.api_trade_history.__wrapped__()
    return captured


@pytest.mark.parametrize("query,expected", [
    ("limit=50", 50),
    ("limit=abc", 100),      # used to be a bare 500
    ("limit=", 100),         # empty -> default
    ("limit=-5", 1),         # negative meant "no limit at all" in SQLite
    ("limit=0", 1),
    ("limit=9999", 500),     # capped, not an error
])
def test_dashboard_limit_is_validated(monkeypatch, query, expected):
    captured = _call_trade_history_api(monkeypatch, query)
    assert captured["limit"] == expected
    assert captured["guild_id"] == GUILD_ID


@pytest.mark.asyncio
async def test_corrupt_offer_json_does_not_break_history():
    ok_id, bad_id = 9501, 9502
    async with aiosqlite.connect(trade_engine.DB_PATH) as db:
        await db.execute(
            "INSERT INTO trade_history (guild_id, user_a, user_b, offer_a,"
            " offer_b, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (GUILD_ID, 11, 22, '{"coins": 5, "items": {}}', '{"coins": 0}',
             datetime.now(timezone.utc).isoformat()))
        await db.execute(
            "INSERT INTO trade_history (guild_id, user_a, user_b, offer_a,"
            " offer_b, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (GUILD_ID, 11, 33, '{"coins": 5', '"not-a-dict"',
             datetime.now(timezone.utc).isoformat()))
        await db.commit()

    rows = await trade_engine.get_trade_history(GUILD_ID, 11)
    assert len(rows) == 2
    corrupt = [r for r in rows if r["corrupt"]]
    healthy = [r for r in rows if not r["corrupt"]]
    assert len(corrupt) == 1 and len(healthy) == 1
    assert corrupt[0]["offer_a"] == {}      # degrades instead of raising
    assert healthy[0]["offer_a"]["coins"] == 5
    assert ok_id != bad_id  # ids above are only documentation of the fixtures


@pytest.mark.asyncio
async def test_two_concurrent_settlements_cannot_share_the_last_slot():
    """The gate is advisory; the transaction is the guarantee.

    Two settlements of the same member race for the one remaining slot,
    with the in-process slot lock bypassed (as a second process would).
    BEGIN IMMEDIATE serializes them, so the loser counts the winner's
    receipt and is refused — the week can never reach five.
    """
    a, b, c = 8301, 8302, 8303
    await _set_balance(a, 1000)
    await _set_balance(b, 1000)
    await _set_balance(c, 1000)
    start, _ = cairo_week_bounds(datetime.now(timezone.utc))
    at = (start + timedelta(days=2)).isoformat()
    for partner in (8401, 8402, 8403):
        await _insert_trade(a, partner, at)

    results = await asyncio.gather(
        trade_engine._execute_trade_locked(
            GUILD_ID, a, _offer(10), b, _offer(1), weekly_quota=4),
        trade_engine._execute_trade_locked(
            GUILD_ID, a, _offer(10), c, _offer(1), weekly_quota=4),
        return_exceptions=True,
    )
    settled = [r for r in results if isinstance(r, dict) and r.get("success")]
    # A lock timeout would also count as "did not settle": neither may ever
    # produce a fifth trade.
    assert len(settled) == 1, results
    assert await trade_engine.count_week_trades(GUILD_ID, a) == 4
    assert await _history_count() == 4

# ═══════════════════════════════════════════════════════════════════════
# H. Reservation release (cancel / timeout) and a session held across the
#    weekly reset. A reservation that is never released would cost the pair
#    a slot for the life of the process, so each release path is pinned.
# ═══════════════════════════════════════════════════════════════════════
_CURRENCY = {
    "coins": {"key": "balance", "name": "Coins", "emoji": "🪙"},
    "diamonds": {"key": "diamonds", "name": "Diamonds", "emoji": "💎"},
}


@pytest.mark.asyncio
async def test_cancel_releases_the_reservation_and_the_pair_lock():
    a, b = member(8801), member(8802)
    session = trade.TradeSession(GUILD_ID, a, b)
    session.message = FakeMessage()
    trade._active_trades[session.key()] = session
    view = trade.TradeView(session, _CURRENCY)

    await view.cancel.callback(FakeInteraction(a))

    assert session.finished is True
    assert trade._active_trades == {}
    assert trade._open_session_count(GUILD_ID, a.id) == 0
    assert trade._open_session_count(GUILD_ID, b.id) == 0
    assert all(item.disabled for item in view.children)

    # The pair lock is gone: the same two members can open a fresh session
    # immediately instead of waiting for a process restart.
    await trade.Trade.trade.callback(
        trade.Trade(bot=None), FakeInteraction(a), b)
    assert len(trade._active_trades) == 1


@pytest.mark.asyncio
async def test_timeout_releases_the_reservation_and_reports_it():
    a, b = member(8901), member(8902)
    session = trade.TradeSession(GUILD_ID, a, b)
    message = FakeMessage()
    session.message = message
    trade._active_trades[session.key()] = session
    view = trade.TradeView(session, _CURRENCY)

    await view.on_timeout()

    assert session.finished is True
    assert trade._active_trades == {}
    assert trade._open_session_count(GUILD_ID, a.id) == 0
    assert "timed out" in message.edits[-1]["content"]

    # A second timeout (the view fires once, but the guard must hold) is a
    # no-op rather than a second edit.
    await view.on_timeout()
    assert len(message.edits) == 1


@pytest.mark.asyncio
async def test_a_session_held_across_the_reset_settles_against_the_new_week():
    """A session opened in the old week is a slot in the old week only.

    At settlement the engine counts the CURRENT week, so the previous week's
    four receipts must not block it — and the open session must not be
    counted twice (history row + in-flight slot).
    """
    a, b = 9001, 9002
    await _set_balance(a, 1000)
    await _set_balance(b, 1000)
    start, _ = cairo_week_bounds(datetime.now(timezone.utc))
    last_week = (start - timedelta(days=1)).isoformat()
    for partner in (9101, 9102, 9103, 9104):
        await _insert_trade(a, partner, last_week)

    # The pair is still holding a session that was opened before the reset.
    session = trade.TradeSession(GUILD_ID, member(a), member(b))
    trade._active_trades[session.key()] = session

    assert await trade_engine.count_week_trades(GUILD_ID, a) == 0
    result = await trade_engine.execute_trade(
        GUILD_ID, a, _offer(100), b, _offer(1), weekly_quota=4,
        idempotency_key=session.idempotency_key)

    assert result["success"] is True, result
    assert "quota" not in result
    # Exactly one trade in the new week, and five rows in total.
    assert await trade_engine.count_week_trades(GUILD_ID, a) == 1
    assert await _history_count() == 5
    assert await _balance(a) == 901


@pytest.mark.asyncio
async def test_rejection_message_carries_the_reset_timestamp_markup(monkeypatch):
    """Members must see WHEN the limit resets, not only that it was hit."""
    initiator, target = member(9201), member(9202)

    async def fake_count(guild_id, user_id, now=None):
        return 4

    monkeypatch.setattr(trade, "count_week_trades", fake_count)
    interaction = FakeInteraction(initiator)
    await trade.Trade.trade.callback(
        trade.Trade(bot=None), interaction, target)

    sent = interaction.response.sent[-1]
    assert sent["ephemeral"] is True
    assert "4/4 completed this week" in sent["content"]
    assert "<t:" in sent["content"] and ":R>" in sent["content"]
    assert "Saturday 00:00 Cairo" in sent["content"]
    assert trade._active_trades == {}


# ═══════════════════════════════════════════════════════════════════════
# I. Dashboard ?user_id validation (malformed input is a client error)
# ═══════════════════════════════════════════════════════════════════════
def _trade_history_route(monkeypatch):
    """The real route body with the auth decorator peeled off."""
    from flask import Flask
    from dashboard.api import trade as api_trade

    captured = {}

    async def fake_history(guild_id, user_id=None, limit=50):
        captured["guild_id"] = guild_id
        captured["user_id"] = user_id
        captured["limit"] = limit
        return []

    monkeypatch.setattr(api_trade, "get_session_guild_id", lambda: GUILD_ID)
    monkeypatch.setattr(api_trade, "run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setitem(
        sys.modules, "utils.trade_engine",
        SimpleNamespace(get_trade_history=fake_history,
                        **{k: v for k, v in vars(trade_engine).items()
                           if k != "get_trade_history"}))
    monkeypatch.setitem(
        sys.modules, "utils.discord_user_cache",
        SimpleNamespace(resolve_users=AsyncMock(return_value={})))
    return api_trade.api_trade_history.__wrapped__, Flask(__name__), captured


def test_dashboard_rejects_a_non_numeric_user_id(monkeypatch):
    route, app, captured = _trade_history_route(monkeypatch)
    with app.test_request_context("/?user_id=abc"):
        response, status = route()
    assert status == 400
    body = response.get_json()
    assert body["success"] is False
    assert "user_id" in body["error"]
    # The malformed id must never reach the query layer.
    assert captured == {}


@pytest.mark.parametrize("query,expected", [
    ("user_id=123456789012345678", 123456789012345678),
    ("user_id=", None),            # empty -> whole-guild history
    ("", None),                    # absent -> whole-guild history
])
def test_dashboard_accepts_numeric_and_empty_user_id(monkeypatch, query,
                                                     expected):
    route, app, captured = _trade_history_route(monkeypatch)
    with app.test_request_context(f"/?{query}"):
        route()
    assert captured["user_id"] == expected


# ═══════════════════════════════════════════════════════════════════════
# J. The commands are guild-only, and /trade stays in the public allowlist
# ═══════════════════════════════════════════════════════════════════════
def test_both_trade_commands_are_guild_only():
    """/trade used to dereference interaction.guild.id with no guild guard.

    Under the guild-install-only install context Discord normally refuses a
    DM invocation first, so this is defence in depth: the command itself now
    declares the restriction too (same decorator as cogs/missions.py).
    """
    for command in (trade.Trade.trade, trade.Trade.trade_history):
        assert command.guild_only is True
        assert command.allowed_contexts is not None
        assert command.allowed_contexts.guild is True
        assert command.allowed_contexts.dm_channel is False


def test_trade_is_still_a_public_slash_command():
    """The allowlist lives in main.py and must not be edited by this patch."""
    main_src = (Path(__file__).resolve().parents[1] / "main.py").read_text(
        encoding="utf-8")
    block = main_src.split("PUBLIC_SLASH_COMMANDS = frozenset({", 1)[1]
    block = block.split("})", 1)[0]
    assert '"trade"' in block
