"""Scratch-only helpers for the Phase 1 regressions (no production credentials).

Import this BEFORE database/cogs/dashboard. Each test executable owns a temp DB;
reset_database() recreates only that path. External boundaries are explicit fakes.
"""
from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_TEMP = tempfile.TemporaryDirectory(prefix="nilive_phase1_")
DB_FILE = Path(_TEMP.name) / "test.db"
os.environ.update(
    DATABASE_PATH=str(DB_FILE), NERO_ENVIRONMENT="production",
    OWNER_ID="999999999", SECRET_KEY="phase1-scratch-only-0123456789abcdef",
    DISCORD_TOKEN="x" * 20 + "." + "x" * 20 + "." + "x" * 20,
    DASHBOARD_DEMO_LOGIN="0",
)

from database import DB_PATH, init_db  # noqa: E402
assert Path(DB_PATH) == DB_FILE, "Refuse to run against a non-test database"
GUILD, USER = 8101, 8201


def execute(sql, args=()):
    with closing(sqlite3.connect(DB_PATH)) as db:
        cursor = db.execute(sql, args)
        db.commit()
        return cursor.lastrowid


def rows(sql, args=()):
    with closing(sqlite3.connect(DB_PATH)) as db:
        return db.execute(sql, args).fetchall()


async def reset_database():
    assert DB_FILE.parent == Path(_TEMP.name)
    for suffix in ("", "-wal", "-shm"):
        Path(str(DB_FILE) + suffix).unlink(missing_ok=True)
    await init_db()
    # Dashboard authorization now requires a freshly synchronized installed
    # guild. This scratch bot is installed by definition; do not let the
    # unrelated Dashboard regressions depend on a Gateway connection.
    from database import sync_bot_guilds, restore_bot_sync_state
    await sync_bot_guilds(
        [{"guild_id": GUILD, "name": "Scratch Guild"}], authoritative=False)
    await restore_bot_sync_state()


def seed_member(user=USER, guild=GUILD, balance=9000, tier=3):
    execute("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild,))
    execute("INSERT INTO levels (guild_id,user_id,xp,level,prestige) "
            "VALUES (?,?,2700055,84,?)", (guild, user, tier))
    execute("INSERT INTO economy (guild_id,user_id,balance,diamonds) "
            "VALUES (?,?,?,138)", (guild, user, balance))


def seed_listing(price=None, tier=6, stock=2, guild=GUILD, enabled=1,
                 kind="prestige", name="Prestige VI", diamonds=None):
    if price is None:
        price = 0 if tier == 6 else 2500
    return execute(
        "INSERT INTO shop_items (guild_id,name,type,price,prestige_tier,"
        "max_stock,current_stock,enabled,price_diamonds) VALUES (?,?,?,?,?,?,?,?,?)",
        (guild, name, kind, price, tier, None if stock is None else max(1, stock),
         stock, enabled, diamonds))


def member(booster=False, user=USER):
    return SimpleNamespace(
        id=user, name="PhaseOne", display_name="Phase One", mention=f"<@{user}>",
        roles=[], display_avatar=SimpleNamespace(url=""),
        joined_at=datetime(2025, 4, 12, tzinfo=timezone.utc),
        premium_since=datetime(2026, 1, 1, tzinfo=timezone.utc) if booster else None,
    )


def bot_for(person, guild=GUILD):
    # `fetch_member` mirrors a live Discord fetch for the same person by
    # default (the member is still present). Production code that requires an
    # authoritative, just-fetched member — Booster-gated Prestige VI activation
    # above all — therefore exercises the same path it does against the real
    # gateway. A test for a removed or stale member replaces
    # `server.fetch_member` with its own AsyncMock/raiser; it never relies on
    # the production code falling back to the cache.
    async def _fetch_member(uid, _person=person):
        if uid == _person.id:
            return _person
        raise LookupError(f"member {uid} not found")

    server = SimpleNamespace(
        id=guild, owner_id=99, get_role=lambda _id: None,
        get_member=lambda uid: person if uid == person.id else None,
        fetch_member=AsyncMock(side_effect=_fetch_member),
        # A real guild object always has these; the Guild-Install gate reads
        # them to tell a full guild (proof of membership) from a partial stub.
        unavailable=False, roles=[SimpleNamespace(id=guild + 1)])
    # A real `discord.Member` always knows its guild. The effective-tier path
    # needs that handle to take an authoritative confirmation fetch, so a
    # double without it models a member that cannot exist.
    person.guild = server
    return SimpleNamespace(get_guild=lambda gid: server if gid == guild else None)


def interaction(booster=False, user=USER, guild=GUILD):
    """A stand-in interaction that satisfies the Guild-Install gate.

    Production authorization requires a Guild Install whose
    `authorizing_integration_owners` names this guild, plus actual bot
    membership. A real gateway interaction always carries both; this fixture
    gives the double the same contract so the existing suites keep exercising
    the paths they were written for, instead of every one of them tripping the
    new gate. Install-context behaviour itself is covered by
    `scripts/test_guild_install_only.py`, not here.
    """
    person = member(booster, user)
    bot = bot_for(person, guild)
    server = bot.get_guild(guild)
    return SimpleNamespace(
        user=person, guild=server, guild_id=guild, client=bot,
        _integration_owners={0: guild},
        type=2, id=1, command=None,
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(),
                                 is_done=lambda: False),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def mutation_snapshot():
    """Rejection must not partially change any of these stores."""
    return {table: rows(f"SELECT * FROM {table} ORDER BY rowid") for table in (
        "levels", "economy", "shop_items", "prestige_vi_activations",
        "purchase_history", "transaction_ledger", "inventory_items", "item_catalog",
    )}


def all_embed_text(embed):
    return "\n".join([embed.title or "", embed.description or ""] +
                     [f"{field.name}\n{field.value}" for field in embed.fields])
