"""Mission rewards are durable once the completion commits (C-MI-2).

The audit's finding: `mission_progress.completed = 1` commits, then the
reward is granted outside the transaction. If that grant fails — an item
name clash, an unreachable role, a misconfigured reward, or the process
dying between commit and grant — the reward was only `print()`ed and gone
for good, because the mission can never complete again for that period.

The fix keeps the same shape (grant immediately, so a working setup still
pays instantly) but makes the debt durable first: the reward is parked in
`pending_rewards` inside the SAME transaction as the completion, then
delivered through `pending_rewards.retry`, which owns the retry /
needs_review / staff-escalation rules. No schema change — both tables
already exist.

Covered here:
  * a refused coins grant is not lost: it is parked, then delivered by
    the normal sweep, exactly once
  * replaying the completion adds no second row and pays nothing twice
  * the XP path is unchanged (queued in-transaction, never double-parked)
  * a role reward the bot cannot deliver lands in staff review instead of
    vanishing

Scratch DB only (DATABASE_PATH below).

    python -m pytest tests/test_mission_reward_durability.py
"""
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("OWNER_ID", "704453350384730237")
os.environ.setdefault(
    "DATABASE_PATH",
    os.path.join(tempfile.gettempdir(), "nilive-mission-durability-scratch.db")
)

import aiosqlite  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402

import database  # noqa: E402
from utils import mission_engine as me  # noqa: E402
from utils import pending_rewards  # noqa: E402
from utils import reward_engine  # noqa: E402
from utils.economy_safe import get_balance  # noqa: E402

GUILD, USER, CHANNEL = 660001, 660002, 660003
ROLE_ID = 660010
_db_ready = False


@pytest_asyncio.fixture(autouse=True)
async def scratch_db():
    global _db_ready
    if not _db_ready:
        await database.init_db()
        await me.ensure_tables()
        _db_ready = True
    async with aiosqlite.connect(me.DB_PATH) as db:
        await db.execute("DELETE FROM missions_definitions WHERE guild_id=?",
                         (GUILD,))
        await db.execute("DELETE FROM mission_progress WHERE guild_id=?",
                         (GUILD,))
        await db.execute("DELETE FROM pending_rewards WHERE guild_id=?",
                         (GUILD,))
        await db.execute("DELETE FROM economy WHERE guild_id=?", (GUILD,))
        await db.commit()
    yield


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append(content)


class FakeMember:
    def __init__(self):
        self.dms = []

    async def send(self, content=None):
        self.dms.append(content)


class FakeBot:
    """Just enough of a bot for notice delivery and coin grants."""

    def __init__(self):
        self.channel = FakeChannel()
        self.member = FakeMember()

    def get_guild(self, guild_id):
        return SimpleNamespace(
            id=guild_id,
            get_member=lambda uid: self.member,
            get_channel=lambda cid: self.channel,
        )


async def _pending_rows(reward_type=None):
    sql = ("SELECT id, user_id, reward_type, status, payload FROM pending_rewards"
           " WHERE guild_id=?")
    args = [GUILD]
    if reward_type:
        sql += " AND reward_type=?"
        args.append(reward_type)
    async with aiosqlite.connect(me.DB_PATH) as db:
        cur = await db.execute(sql + " ORDER BY id", args)
        return await cur.fetchall()


async def _definition(**kwargs):
    payload = dict(name="Chatter", mtype="messages", target=1,
                   reward_type="coins", reward_value="500", period="daily")
    payload.update(kwargs)
    return await me.create_definition(GUILD, **payload)


def _refusing_give_reward(*args, **kwargs):
    """A grant that is definitely refused (nothing was delivered)."""
    async def _inner(*a, **k):
        return {"success": False, "pending": False, "error": "grant refused"}
    return _inner()


@pytest.mark.asyncio
async def test_refused_coin_reward_is_parked_and_then_delivered_once(monkeypatch):
    await _definition(reward_value="500")
    original = reward_engine.give_reward
    async def refuse(*args, **kwargs):
        return {"success": False, "pending": False, "error": "grant refused"}
    monkeypatch.setattr(reward_engine, "give_reward", refuse)

    completed = await me.record_activity(
        FakeBot(), GUILD, USER, "messages", 1, channel_id=CHANNEL)

    assert [d["reward_type"] for d in completed] == ["coins"]
    # The completion committed and the debt committed with it.
    rows = await _pending_rows("coins")
    assert len(rows) == 1
    assert rows[0][3] == "pending"
    assert "idempotency_key" in rows[0][4]
    # Nothing was paid yet.
    assert (await get_balance(GUILD, USER)) == 0

    # Delivery machinery is restored: the ordinary sweep pays it, once.
    monkeypatch.setattr(reward_engine, "give_reward", original)
    outcome = await pending_rewards.retry(FakeBot())
    assert outcome["delivered"] == 1
    assert (await get_balance(GUILD, USER)) == 500
    assert [r[3] for r in await _pending_rows("coins")] == ["delivered"]

    again = await pending_rewards.retry(FakeBot())
    assert again["delivered"] == 0
    assert (await get_balance(GUILD, USER)) == 500


@pytest.mark.asyncio
async def test_replaying_the_completion_does_not_park_a_second_reward(monkeypatch):
    await _definition(reward_value="500")
    async def refuse(*args, **kwargs):
        return {"success": False, "pending": False, "error": "grant refused"}
    monkeypatch.setattr(reward_engine, "give_reward", refuse)

    first = await me.record_activity(
        FakeBot(), GUILD, USER, "messages", 1, channel_id=CHANNEL)
    second = await me.record_activity(
        FakeBot(), GUILD, USER, "messages", 1, channel_id=CHANNEL)

    assert len(first) == 1
    assert second == []                     # already completed this period
    assert len(await _pending_rows("coins")) == 1


@pytest.mark.asyncio
async def test_xp_rewards_keep_the_existing_in_transaction_queue(monkeypatch):
    await _definition(name="XP mission", reward_type="xp", reward_value="25")
    async def refuse(*args, **kwargs):
        return {"success": False, "pending": False, "error": "grant refused"}
    monkeypatch.setattr(reward_engine, "give_reward", refuse)

    completed = await me.record_activity(
        FakeBot(), GUILD, USER, "messages", 1, channel_id=CHANNEL)

    assert [d["reward_type"] for d in completed] == ["xp"]
    # XP has its own durable queue (reward_grants); it must not also show up
    # as a pending reward, or a retry would pay it twice.
    assert await _pending_rows("xp") == []


@pytest.mark.asyncio
async def test_undeliverable_role_reward_goes_to_review_not_nowhere():
    """The reward the old code lost with a print(): an unknown outcome must
    be visible to staff, and must not be paid automatically."""
    await _definition(name="Role mission", reward_type="role",
                      reward_value=str(ROLE_ID))

    completed = await me.record_activity(
        None, GUILD, USER, "messages", 1, channel_id=CHANNEL)   # no bot: role fails

    assert [d["reward_type"] for d in completed] == ["role"]
    rows = await _pending_rows("role")
    assert len(rows) == 1
    # `needs_review` = "we don't know whether the role landed", which is the
    # conservative bucket: staff decide, it is never auto-paid twice.
    assert rows[0][3] in ("pending", "needs_review")
    assert rows[0][3] != "delivered"


@pytest.mark.asyncio
async def test_a_park_fault_does_not_cost_the_member_the_completion(monkeypatch):
    """If pending_rewards itself is unavailable, the completion must still
    commit (progress is not lost) and the reward gets the single direct
    attempt this path used before — degraded, not dropped."""
    await _definition(reward_value="500")

    async def broken_park(*args, **kwargs):
        raise RuntimeError("pending_rewards unavailable")

    monkeypatch.setattr(pending_rewards, "park", broken_park)

    completed = await me.record_activity(
        FakeBot(), GUILD, USER, "messages", 1, channel_id=CHANNEL)

    assert [d["reward_type"] for d in completed] == ["coins"]
    assert await _pending_rows("coins") == []
    assert (await get_balance(GUILD, USER)) == 500

# ═══════════════════════════════════════════════════════════════════════
# The happy path: an immediate delivery must not leave a debt behind
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_a_working_grant_pays_once_and_leaves_no_pending_row():
    """The row is crash insurance, not a delivery log.

    A mission reward that lands on the first attempt must pay exactly once
    and drop the parked row again; leaving it would make every future
    sweep see a debt that is already settled.
    """
    await _definition(reward_value="500")

    completed = await me.record_activity(
        FakeBot(), GUILD, USER, "messages", 1, channel_id=CHANNEL)

    assert [d["reward_type"] for d in completed] == ["coins"]
    assert await get_balance(GUILD, USER) == 500
    assert await _pending_rows("coins") == []


# ═══════════════════════════════════════════════════════════════════════
# discard_delivered is guarded on the delivered status only
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_discard_delivered_never_removes_an_undelivered_reward():
    row_id = await pending_rewards.park(
        GUILD, USER, "coins", {"amount": 250}, source="mission",
        reason="test hold", error="simulated")

    # Still pending: every guard refuses, and the row survives.
    assert await pending_rewards.discard_delivered(
        row_id, guild_id=GUILD, user_id=USER) is False
    assert await pending_rewards.discard_delivered(
        row_id, guild_id=GUILD + 1) is False
    assert await pending_rewards.discard_delivered(
        row_id, user_id=USER + 1) is False
    rows = await _pending_rows("coins")
    assert [r[0] for r in rows] == [row_id] and rows[0][3] == "pending"

    # Only a row that actually reached `delivered` may be dropped, and only
    # once.
    async with aiosqlite.connect(me.DB_PATH) as db:
        await db.execute(
            "UPDATE pending_rewards SET status='delivered' WHERE id=?",
            (row_id,))
        await db.commit()
    assert await pending_rewards.discard_delivered(
        row_id, guild_id=GUILD, user_id=USER) is True
    assert await _pending_rows("coins") == []
    assert await pending_rewards.discard_delivered(row_id) is False


# ═══════════════════════════════════════════════════════════════════════
# One broken reward must not strand the next mission's reward
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_a_failing_reward_does_not_strand_the_next_mission(monkeypatch):
    await _definition(name="A mission", reward_value="100")
    await _definition(name="B mission", reward_value="200")
    original = reward_engine.give_reward

    async def selective(*args, **kwargs):
        if "Mission complete: A mission" in str(kwargs.get("reason")):
            raise RuntimeError("grant blew up")
        return await original(*args, **kwargs)

    monkeypatch.setattr(reward_engine, "give_reward", selective)

    completed = await me.record_activity(
        FakeBot(), GUILD, USER, "messages", 1, channel_id=CHANNEL)

    assert {d["name"] for d in completed} == {"A mission", "B mission"}
    # B paid; A is held, visible, and not lost.
    assert await get_balance(GUILD, USER) == 200
    rows = await _pending_rows("coins")
    assert len(rows) == 1
    assert rows[0][3] in ("pending", "needs_review", "delivering")


# ═══════════════════════════════════════════════════════════════════════
# The message listener isolates its own failures
# ═══════════════════════════════════════════════════════════════════════
class _ListenerMessage:
    def __init__(self, *, bot=False, guild_id=GUILD, channel_id=CHANNEL):
        self.author = SimpleNamespace(id=USER, bot=bot)
        self.guild = SimpleNamespace(id=guild_id)
        self.channel = SimpleNamespace(id=channel_id)


@pytest.mark.asyncio
async def test_message_listener_failure_does_not_escape(monkeypatch, capsys):
    """A locked database must be a log line, not an unhandled task error.

    `bot.dispatch` runs every listener of `activity_message`; an exception
    escaping this one is reported against the event, not against missions,
    and hides the real cause.
    """
    from cogs import missions as missions_cog

    cog = missions_cog.Missions(bot=None)
    seen = {}

    async def boom(*args, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("database is locked")

    monkeypatch.setattr(missions_cog, "record_activities", boom)

    await cog.on_activity_message(_ListenerMessage(), 7)   # must not raise

    assert seen.get("channel_id") == CHANNEL
    out = capsys.readouterr().out
    assert "[MISSIONS] message activity error" in out
    assert "database is locked" in out
    assert str(USER) in out and str(GUILD) in out


@pytest.mark.asyncio
async def test_message_listener_ignores_bots_and_dms(monkeypatch):
    from cogs import missions as missions_cog

    cog = missions_cog.Missions(bot=None)
    calls = []

    async def record(*args, **kwargs):
        calls.append(args)

    monkeypatch.setattr(missions_cog, "record_activities", record)

    await cog.on_activity_message(_ListenerMessage(bot=True), 5)
    dm = _ListenerMessage()
    dm.guild = None
    await cog.on_activity_message(dm, 5)
    assert calls == []


# ═══════════════════════════════════════════════════════════════════════
# Held-reward notice + pending-reward label accuracy (P2 fixes)
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_held_reward_notice_names_the_real_cause_per_type():
    bot = FakeBot()

    await me._notify_held_reward(
        bot, GUILD, USER, {"name": "Coin mission", "reward_type": "coins"},
        CHANNEL)
    coins_text = bot.member.dms[-1]
    assert "Coin mission" in coins_text
    assert "payout problem" in coins_text
    assert "item conflict" not in coins_text
    assert "/inventory" not in coins_text

    await me._notify_held_reward(
        bot, GUILD, USER, {"name": "Role mission", "reward_type": "role"},
        CHANNEL)
    role_text = bot.member.dms[-1]
    assert "role assignment problem" in role_text
    assert "/inventory" not in role_text

    await me._notify_held_reward(
        bot, GUILD, USER, {"name": "Item mission", "reward_type": "item"},
        CHANNEL)
    item_text = bot.member.dms[-1]
    assert "item conflict" in item_text
    assert "/inventory" in item_text


def test_pending_reward_labels_show_currency_amounts():
    assert pending_rewards.describe(
        {"reward_type": "coins", "payload": {"amount": 500}}) == "500 coins"
    assert pending_rewards.describe(
        {"reward_type": "diamonds", "payload": {"amount": 3}}) == "3 diamonds"
    # A payload without an amount keeps the old bare label instead of raising.
    assert pending_rewards.describe(
        {"reward_type": "coins", "payload": {}}) == "coins"
    assert pending_rewards.describe(
        {"reward_type": "item",
         "payload": {"item_name": "Tonic", "amount": 2}}) == "2× Tonic"
    assert pending_rewards.describe(
        {"reward_type": "role", "payload": {"role_id": ROLE_ID}}) == (
            f"Role <@&{ROLE_ID}>")
