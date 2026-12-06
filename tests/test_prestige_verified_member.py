"""D2 — a verified (just-fetched) member must never be replaced by the cache.

The audit reproduced a duplicate activation/receipt: `_reconcile_vi_activation`
reassigned `member = guild.get_member(user_id)` even when the caller passed
`verified=True`. A stale cache entry showing `premium_since=None` for a member
who was boosting made the function report "stale", delete a live activation,
and let the caller insert it again — writing a second purchase receipt for the
same boost session.

These tests pin the corrected behaviour and the cases that must not regress.
"""
import asyncio
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

# OWNER_ID is read by database.py at import, so it must be seeded before the
# import below; setdefault keeps any value another module already exported.
os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("SECRET_KEY",
                      "testsecretkey0123456789abcdef0123456789")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiosqlite  # noqa: E402

import database  # noqa: E402
import utils.prestige as prestige  # noqa: E402

GUILD = 900001
USER = 500001
ITEM = 999
BOOST = datetime(2026, 1, 1, tzinfo=timezone.utc)

# DB path/env state is switched in setup_module and restored in teardown_module
# rather than at import, so this module is independent of whatever another test
# module did to database.DB_PATH / DATABASE_PATH in the same pytest process.
# ``database`` and ``utils.prestige`` snapshot DB_PATH at import, so both must be
# repointed together before init_db() runs.
_TMP = None
_SAVED_DB_STATE = None


class Member:
    """A real `discord.Member`'s shape: `premium_since` is always present."""

    __slots__ = ("id", "premium_since", "guild", "roles")

    def __init__(self, premium_since):
        self.id = USER
        self.premium_since = premium_since
        self.roles = []
        self.guild = None


def _guild(cache_member, fetch_result=None, fetch_raises=False):
    async def _fetch(_uid):
        if fetch_raises:
            raise RuntimeError("HTTP 429")
        return fetch_result

    guild = SimpleNamespace(id=GUILD, get_member=lambda _uid: cache_member,
                            fetch_member=_fetch)
    if cache_member is not None:
        cache_member.guild = guild
    if fetch_result is not None:
        fetch_result.guild = guild
    return guild


def _bot(guild):
    return SimpleNamespace(get_guild=lambda gid: guild if gid == GUILD else None)


async def _reset(activated_at=None, receipt=False):
    async with aiosqlite.connect(prestige.DB_PATH) as db:
        await db.execute("DELETE FROM prestige_vi_activations WHERE guild_id=?",
                         (GUILD,))
        await db.execute("DELETE FROM purchase_history WHERE guild_id=?",
                         (GUILD,))
        await db.execute(
            "INSERT OR REPLACE INTO shop_items "
            "(id,guild_id,name,price,type,prestige_tier,enabled) "
            "VALUES (?,?,'Prestige VI',0,'prestige',6,1)", (ITEM, GUILD))
        if activated_at is not None:
            await db.execute(
                "INSERT INTO prestige_vi_activations "
                "(guild_id,user_id,activated_at) VALUES (?,?,?)",
                (GUILD, USER, activated_at.isoformat()))
        if receipt:
            await db.execute(
                "INSERT INTO purchase_history (guild_id,user_id,"
                "user_display_name,item_id,item_name,price_paid,currency_paid) "
                "VALUES (?,?,'',?,'Prestige VI',0,'balance')",
                (GUILD, USER, ITEM))
        await db.commit()


async def _counts():
    async with aiosqlite.connect(prestige.DB_PATH) as db:
        act = len(await (await db.execute(
            "SELECT 1 FROM prestige_vi_activations WHERE guild_id=? AND user_id=?",
            (GUILD, USER))).fetchall())
        rec = len(await (await db.execute(
            "SELECT 1 FROM purchase_history WHERE guild_id=? AND user_id=? "
            "AND item_id=?", (GUILD, USER, ITEM))).fetchall())
    return act, rec


def _run(coro):
    return asyncio.run(coro)


def setup_module(module):
    global _TMP, _SAVED_DB_STATE
    _SAVED_DB_STATE = (
        database.DB_PATH,
        prestige.DB_PATH,
        os.environ.get("DATABASE_PATH"),
    )
    _TMP = tempfile.mkdtemp(prefix="prestige-verified-")
    os.environ["DATABASE_PATH"] = os.path.join(_TMP, "test.db")
    database.DB_PATH = prestige.DB_PATH = os.environ["DATABASE_PATH"]
    _run(database.init_db())


def teardown_module(module):
    global _TMP, _SAVED_DB_STATE
    database.DB_PATH, prestige.DB_PATH, previous_database_path = _SAVED_DB_STATE
    if previous_database_path is None:
        os.environ.pop("DATABASE_PATH", None)
    else:
        os.environ["DATABASE_PATH"] = previous_database_path
    _SAVED_DB_STATE = None
    if _TMP:
        shutil.rmtree(_TMP, ignore_errors=True)
        _TMP = None


def test_stale_cache_booster_refused_and_receipts_preserved():
    """The audited scenario: fresh fetch says boosting, cache says not."""
    async def scenario():
        await _reset(activated_at=BOOST, receipt=True)
        cache = Member(None)          # stale: still reads as "not boosting"
        fresh = Member(BOOST)         # authoritative: currently boosting
        guild = _guild(cache, fetch_result=fresh)
        bot = _bot(guild)

        raised = None
        try:
            await prestige.activate_booster_prestige(
                GUILD, USER, 0, item_id=ITEM, bot=bot)
        except prestige.PrestigeError as exc:
            raised = str(exc)
        return raised, await _counts()

    raised, (act, rec) = _run(scenario())
    assert raised is not None, "a second activation was granted (duplicate)"
    assert "already activated" in raised.lower(), raised
    assert act == 1, f"expected exactly one activation row, got {act}"
    assert rec == 1, f"expected exactly one receipt, got {rec}"


def test_verified_member_survives_the_cache_reassignment():
    """Directly: a verified member must not be swapped for `get_member()`."""
    async def scenario():
        await _reset(activated_at=BOOST)
        cache = Member(None)
        fresh = Member(BOOST)
        guild = _guild(cache, fetch_result=fresh)
        async with aiosqlite.connect(prestige.DB_PATH) as db:
            active = await prestige._reconcile_vi_activation(
                db, GUILD, USER, fresh, verified=True, guild=guild)
            await db.commit()
        return active, await _counts()

    active, (act, _rec) = _run(scenario())
    assert active is True, "a verified live booster was treated as stale"
    assert act == 1, "the verified activation was deleted"


def test_genuinely_new_boost_session_still_expires_the_old_row():
    async def scenario():
        old = datetime.now(timezone.utc) - timedelta(days=2)
        await _reset(activated_at=old)
        new_boost = datetime.now(timezone.utc) - timedelta(minutes=5)
        member = Member(new_boost)
        guild = _guild(member, fetch_result=member)
        bot = _bot(guild)
        await prestige.activate_booster_prestige(
            GUILD, USER, 0, item_id=ITEM, bot=bot)
        return await _counts()

    act, rec = _run(scenario())
    assert act == 1, "a new boost session should replace the stale row"
    assert rec == 1


def test_fetch_failure_still_fails_closed():
    async def scenario():
        await _reset()
        member = Member(None)
        guild = _guild(member, fetch_raises=True)
        bot = _bot(guild)
        raised = None
        try:
            await prestige.activate_booster_prestige(
                GUILD, USER, 0, item_id=ITEM, bot=bot)
        except prestige.PrestigeError as exc:
            raised = str(exc)
        return raised, await _counts()

    raised, (act, rec) = _run(scenario())
    assert raised is not None, "a failed fetch must not grant"
    assert act == 0 and rec == 0, "a failed fetch must write nothing"


def test_unverified_live_booster_still_preserved_on_stale_cache():
    """A cache-only "not boosting" may never delete a live activation."""
    async def scenario():
        await _reset(activated_at=BOOST)
        cache = Member(None)          # stale
        fresh = Member(BOOST)         # what a fetch would say
        guild = _guild(cache, fetch_result=fresh)
        async with aiosqlite.connect(prestige.DB_PATH) as db:
            active = await prestige._reconcile_vi_activation(
                db, GUILD, USER, cache, verified=False, guild=guild)
            await db.commit()
        return active, await _counts()

    active, (act, _rec) = _run(scenario())
    assert active is True, "the confirmation fetch should have granted VI"
    assert act == 1
