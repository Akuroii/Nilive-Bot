"""/trade security gate: minimum server membership age + weekly trade limit.

- No one may use /trade until they've been a member of the server for at
  least MIN_SERVER_MEMBERSHIP_DAYS (7) days — checked for BOTH the
  initiator and the target member.
- No one may open more than WEEKLY_TRADE_LIMIT (4) trades in one Cairo
  calendar week (Saturday 00:00 Cairo -> next Saturday 00:00 Cairo), also
  checked for both sides. The week is read off trade_history.created_at
  (utils/trade_engine.count_week_trades / cairo_week_window) and open
  sessions the member is holding are counted on top, so the limit resets
  for everyone together and unused trades do not carry over. The week
  boundary itself, concurrent sessions and settlement-time enforcement are
  covered by tests/test_trade_weekly_quota.py.

Both checks happen before a TradeSession is created, so a disqualified
pair never gets an open trade to begin with.
"""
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
    "DATABASE_PATH", os.path.join(tempfile.gettempdir(), "nilive-trade-security-gate-scratch.db")
)

import discord  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402

from cogs import trade  # noqa: E402
from utils import trade_engine  # noqa: E402

GUILD_ID = 424242


def member(user_id, *, days_in_server=30, bot=False):
    joined_at = datetime.now(timezone.utc) - timedelta(days=days_in_server)
    return SimpleNamespace(
        id=user_id, mention=f"<@{user_id}>", bot=bot, joined_at=joined_at,
        display_name=f"User{user_id}")


class FakeResponse:
    def __init__(self):
        self.sent = None

    async def send_message(self, content=None, *, ephemeral=False, embed=None, view=None):
        # The gate denials only ever pass (content, ephemeral=True); a
        # passing case reaches the real success path instead, which also
        # passes embed/view -- accept and ignore those so "the gate let
        # this through" is what's under test here, not the rest of the
        # (already covered, elsewhere) trade-session UI.
        self.sent = {"content": content, "ephemeral": ephemeral}


class FakeInteraction:
    def __init__(self, user, guild_id=GUILD_ID):
        self.user = user
        self.guild = SimpleNamespace(id=guild_id)
        self.response = FakeResponse()
        self._original_response = SimpleNamespace(id=1)

    async def original_response(self):
        return self._original_response


@pytest.fixture(autouse=True)
def clean_active_trades():
    trade._active_trades.clear()
    yield
    trade._active_trades.clear()


@pytest_asyncio.fixture(autouse=True)
async def reset_trade_history_db():
    # The scratch DB file (set via DATABASE_PATH above) persists across
    # separate test-process runs, not just within one run -- wipe this
    # guild's rows before every test so repeated local reruns can't leak
    # old trade_history rows into count_week_trades() and skew the
    # weekly-limit checks.
    import aiosqlite
    await trade_engine.ensure_trade_table()
    async with aiosqlite.connect(trade_engine.DB_PATH) as db:
        await db.execute("DELETE FROM trade_history WHERE guild_id = ?", (GUILD_ID,))
        await db.commit()
    yield


@pytest.fixture(autouse=True)
def isolated_currency(monkeypatch):
    # The command path beyond the gate calls get_currency_config() — not
    # under test here, so make it a no-op so a passing-gate case doesn't
    # need a live DB row for currency config.
    monkeypatch.setattr(
        trade, "get_currency_config",
        AsyncMock(return_value={
            "coins": {"key": "balance", "name": "Coins", "emoji": "🪙"},
            "diamonds": {"key": "diamonds", "name": "Diamonds", "emoji": "💎"},
        }))


@pytest.mark.asyncio
async def test_new_initiator_is_blocked():
    cog = trade.Trade(bot=None)
    initiator = member(11, days_in_server=2)
    target = member(22, days_in_server=30)
    interaction = FakeInteraction(initiator)

    await trade.Trade.trade.callback(cog, interaction, target)

    assert interaction.response.sent is not None
    assert "7 days" in interaction.response.sent["content"]
    assert initiator.mention in interaction.response.sent["content"]
    assert interaction.response.sent["ephemeral"] is True
    assert trade._active_trades == {}


@pytest.mark.asyncio
async def test_new_target_is_blocked_even_if_initiator_is_eligible():
    cog = trade.Trade(bot=None)
    initiator = member(11, days_in_server=30)
    target = member(22, days_in_server=1)
    interaction = FakeInteraction(initiator)

    await trade.Trade.trade.callback(cog, interaction, target)

    assert interaction.response.sent is not None
    assert "7 days" in interaction.response.sent["content"]
    assert target.mention in interaction.response.sent["content"]
    assert trade._active_trades == {}


@pytest.mark.asyncio
async def test_exactly_seven_days_is_eligible():
    cog = trade.Trade(bot=None)
    # Slightly over 7 days to avoid a flaky exact-boundary race against
    # wall-clock time between fixture construction and the check itself.
    initiator = member(11, days_in_server=7)
    target = member(22, days_in_server=7)
    interaction = FakeInteraction(initiator)

    await trade.Trade.trade.callback(cog, interaction, target)

    # Passed the age gate (and the weekly-limit gate, both 0/4) -> the
    # real trade-opening message went out (not ephemeral), not a gate
    # denial.
    assert interaction.response.sent is not None
    assert interaction.response.sent["ephemeral"] is False
    assert len(trade._active_trades) == 1


@pytest.mark.asyncio
async def test_missing_joined_at_fails_closed():
    cog = trade.Trade(bot=None)
    initiator = SimpleNamespace(id=11, mention="<@11>", bot=False, joined_at=None)
    target = member(22, days_in_server=30)
    interaction = FakeInteraction(initiator)

    await trade.Trade.trade.callback(cog, interaction, target)

    assert interaction.response.sent is not None
    assert "7 days" in interaction.response.sent["content"]
    assert trade._active_trades == {}


@pytest.mark.asyncio
async def test_weekly_limit_blocks_the_initiator_at_four_recent_trades(monkeypatch):
    cog = trade.Trade(bot=None)
    initiator = member(11, days_in_server=30)
    target = member(22, days_in_server=30)
    interaction = FakeInteraction(initiator)

    async def fake_count(guild_id, user_id, now=None):
        return 4 if user_id == initiator.id else 0

    monkeypatch.setattr(trade, "count_week_trades", fake_count)

    await trade.Trade.trade.callback(cog, interaction, target)

    assert interaction.response.sent is not None
    assert "weekly trade limit" in interaction.response.sent["content"]
    assert initiator.mention in interaction.response.sent["content"]
    assert trade._active_trades == {}


@pytest.mark.asyncio
async def test_weekly_limit_blocks_the_target_too(monkeypatch):
    cog = trade.Trade(bot=None)
    initiator = member(11, days_in_server=30)
    target = member(22, days_in_server=30)
    interaction = FakeInteraction(initiator)

    async def fake_count(guild_id, user_id, now=None):
        return 4 if user_id == target.id else 1

    monkeypatch.setattr(trade, "count_week_trades", fake_count)

    await trade.Trade.trade.callback(cog, interaction, target)

    assert interaction.response.sent is not None
    assert "weekly trade limit" in interaction.response.sent["content"]
    assert target.mention in interaction.response.sent["content"]
    assert trade._active_trades == {}


@pytest.mark.asyncio
async def test_three_recent_trades_is_still_allowed(monkeypatch):
    cog = trade.Trade(bot=None)
    initiator = member(11, days_in_server=30)
    target = member(22, days_in_server=30)
    interaction = FakeInteraction(initiator)

    monkeypatch.setattr(trade, "count_week_trades",
                        AsyncMock(return_value=3))

    await trade.Trade.trade.callback(cog, interaction, target)

    assert interaction.response.sent is not None
    assert interaction.response.sent["ephemeral"] is False
    assert len(trade._active_trades) == 1


# count_recent_trades() itself, exercised against the real trade_history table.
@pytest.mark.asyncio
async def test_count_recent_trades_counts_both_slots_and_respects_the_window():
    await trade_engine.ensure_trade_table()
    import aiosqlite
    async with aiosqlite.connect(trade_engine.DB_PATH) as db:
        # One trade 3 days ago (inside the 7-day window) involving user 11
        # as user_a, one trade 10 days ago (outside the window) involving
        # user 11 as user_b, and one trade 1 day ago between two other
        # users that shouldn't count for user 11 at all.
        await db.execute(
            "INSERT INTO trade_history (guild_id, user_a, user_b, offer_a, offer_b, created_at) "
            "VALUES (?, ?, ?, '{}', '{}', datetime('now', '-3 days'))",
            (GUILD_ID, 11, 999))
        await db.execute(
            "INSERT INTO trade_history (guild_id, user_a, user_b, offer_a, offer_b, created_at) "
            "VALUES (?, ?, ?, '{}', '{}', datetime('now', '-10 days'))",
            (GUILD_ID, 999, 11))
        await db.execute(
            "INSERT INTO trade_history (guild_id, user_a, user_b, offer_a, offer_b, created_at) "
            "VALUES (?, ?, ?, '{}', '{}', datetime('now', '-1 days'))",
            (GUILD_ID, 999, 998))
        await db.commit()

    count = await trade_engine.count_recent_trades(GUILD_ID, 11, days=7)
    assert count == 1
