"""A command gate that cannot be read must block the command, not fail silently.

Regression for the production complaint "the bot shows *This interaction failed*
and nothing happens": ``check_command_toggles`` used to let a ``sqlite3`` error
(lock, I/O, closed DB) propagate out of ``NeroCommandTree.interaction_check``.
discord.py treats an exception raised by a check as a failed check, so the
interaction was never answered — the member saw no message at all.

The rules this test pins down:

* a DB failure must NOT raise out of the gate;
* it must NOT grant the command either (no fail-open): a guild that disabled
  ``/rank`` stays blocked when the gate read fails;
* the member must get an explicit, ephemeral reason they can act on;
* the whole decision must land inside Discord's ~3 s acknowledgement window, so
  the gate read is bounded well below it;
* the bounded read must not leak an aiosqlite worker thread that would hang
  interpreter shutdown (the returned coroutine is still awaited to completion).

Scratch SQLite only; never touches a real database.

    python tests/test_command_gate_db_failure.py
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

SCRATCH = tempfile.mkdtemp(prefix="nilive-gate-dbfail-")
os.environ.update({
    "DATABASE_PATH": os.path.join(SCRATCH, "scratch.db"),
    "NERO_ENVIRONMENT": "production",
    "OWNER_ID": "999999999",
    "SECRET_KEY": "g" * 48,
    "DISCORD_TOKEN": "M" * 24 + "." + "A" * 6 + "." + "B" * 27,
})

import discord  # noqa: E402

from utils import command_gating  # noqa: E402
from utils.command_gating import (  # noqa: E402
    GATE_DB_ERROR_MESSAGE,
    GATE_READ_BUSY_TIMEOUT_MS,
    check_command_toggles,
    load_command_gate_rows,
)

GUILD_ID, CHANNEL_ID, MEMBER_ID = 9001, 9101, 9201


class _Member:
    """Minimal member: no Discord Administrator, no roles."""

    id = MEMBER_ID
    roles = ()

    @property
    def guild_permissions(self):
        return discord.Permissions.none()


def _make_db_with_disabled_rank(path: str) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute(
            "CREATE TABLE command_toggles (guild_id INTEGER, command_name TEXT, "
            "enabled INTEGER, allowed_roles TEXT, allowed_channels TEXT, "
            "owner_only INTEGER, cooldown_seconds INTEGER, "
            "bypass_cooldown_roles TEXT, error_message TEXT, "
            "enabled_roles TEXT, disabled_roles TEXT, enabled_channels TEXT, "
            "disabled_channels TEXT)")
        con.execute(
            "CREATE TABLE command_access_policies (guild_id INTEGER, "
            "command_name TEXT, access_mode TEXT, role_ids_json TEXT)")
        # /rank is DISABLED for this guild. Any fail-open path would run it.
        con.execute("INSERT INTO command_toggles (guild_id, command_name, enabled) "
                    "VALUES (?, 'rank', 0)", (GUILD_ID,))
        con.commit()
    finally:
        con.close()


class GateDbFailureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db_path = os.path.join(tempfile.mkdtemp(prefix="nilive-gate-"), "gate.db")
        _make_db_with_disabled_rank(self.db_path)
        import database
        self._prev_db = database.DB_PATH
        database.DB_PATH = self.db_path

    def tearDown(self):
        import database
        database.DB_PATH = self._prev_db

    def _exclusive_lock(self):
        """Hold a write lock the way a long write transaction would."""
        con = sqlite3.connect(self.db_path)
        con.execute("BEGIN EXCLUSIVE")
        return con

    def _gate_kwargs(self):
        return dict(guild_id=GUILD_ID, command_name="rank", member=_Member(),
                    channel_id=CHANNEL_ID, cooldowns={})

    async def test_healthy_read_still_respects_the_disabled_row(self):
        allowed, msg = await check_command_toggles(**self._gate_kwargs())
        self.assertFalse(allowed, "healthy DB must still honour enabled=0")
        self.assertIn("disabled", (msg or "").lower())

    async def test_locked_database_denies_instead_of_raising(self):
        lock = self._exclusive_lock()
        try:
            started = time.monotonic()
            allowed, msg = await check_command_toggles(**self._gate_kwargs())
            elapsed = time.monotonic() - started
        finally:
            lock.rollback()
            lock.close()
        self.assertFalse(allowed, "a gate that cannot be read must not grant access")
        self.assertEqual(msg, GATE_DB_ERROR_MESSAGE,
                         "the member needs a reason that is not 'permission denied'")
        self.assertLess(elapsed, 3.0,
                        f"gate took {elapsed:.2f}s; Discord's ack window is ~3s")

    async def test_closed_database_does_not_raise(self):
        # Point the gate at a path SQLite cannot open at all.
        import database
        database.DB_PATH = os.path.join(SCRATCH, "missing-dir", "nope.db")
        allowed, msg = await check_command_toggles(**self._gate_kwargs())
        self.assertFalse(allowed)
        self.assertEqual(msg, GATE_DB_ERROR_MESSAGE)

    async def test_gate_read_busy_timeout_is_below_the_ack_window(self):
        self.assertGreater(GATE_READ_BUSY_TIMEOUT_MS, 0)
        self.assertLess(GATE_READ_BUSY_TIMEOUT_MS, 3000,
                        "the gate read must not outlive Discord's ack window")

    async def test_bounded_read_leaves_no_worker_thread_hanging_exit(self):
        # An aiosqlite ``Connection`` that is abandoned (cancelled) while its
        # worker thread is still blocked keeps that NON-daemon thread alive and
        # hangs interpreter shutdown. The bounded read must therefore let the
        # underlying read finish and close the connection rather than abandon it.
        import gc
        import aiosqlite

        before = {c for c in gc.get_objects() if isinstance(c, aiosqlite.Connection)}
        lock = self._exclusive_lock()
        try:
            started = time.monotonic()
            await load_command_gate_rows(GUILD_ID, "rank")
            elapsed = time.monotonic() - started
        finally:
            lock.rollback()
            lock.close()
        self.assertLess(elapsed, 3.0, "bounded read exceeded the ack window")

        # The worker thread notices the stop flag on its next queue poll, so give
        # it one poll interval to exit before calling it leaked.
        deadline = time.monotonic() + 1.0
        leaked = []
        while time.monotonic() < deadline:
            leaked = [c for c in gc.get_objects()
                      if isinstance(c, aiosqlite.Connection) and c not in before
                      and (c._running or c.is_alive())]
            if not leaked:
                break
            await asyncio.sleep(0.05)
        self.assertEqual(leaked, [], "an aiosqlite worker thread was left running")

    async def test_alias_path_gets_the_same_fail_closed_answer(self):
        # The alias gate calls the same helper; it must answer, not crash.
        from cogs.command_aliases import AliasGateError, CommandAliases
        from types import SimpleNamespace

        lock = self._exclusive_lock()
        try:
            cog = object.__new__(CommandAliases)
            cog.bot = None
            gate = cog._make_gate("rank")
            ctx = SimpleNamespace(
                guild=SimpleNamespace(id=GUILD_ID, owner_id=None),
                author=_Member(),
                channel=SimpleNamespace(id=CHANNEL_ID),
                bot=None,
            )
            with self.assertRaises(AliasGateError) as caught:
                await gate(ctx)
        finally:
            lock.rollback()
            lock.close()
        self.assertEqual(str(caught.exception), GATE_DB_ERROR_MESSAGE)


if __name__ == "__main__":
    unittest.main()
