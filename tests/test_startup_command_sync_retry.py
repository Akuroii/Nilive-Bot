"""The startup command sync must survive a transient Discord failure.

``on_ready`` used to call ``bot.tree.sync()`` exactly once and log the error.
A 5xx / rate-limit blip at that instant left the deployment running with local
slash commands that had never been published to Discord, with no retry until
the next whole-bot restart.

These tests pin the new behaviour:

* a transient failure is retried, and a later success still publishes the
  runtime catalog and marks the tree synced;
* retries are BOUNDED: a permanent failure raises after the last attempt and
  is not swallowed;
* the existing one-shot contract of ``sync_startup_commands`` (and its
  concurrency coalescing) is unchanged.

Scratch database only; no Discord network (``tree.sync`` is a stub).

    python -m pytest -q tests/test_startup_command_sync_retry.py
    python tests/test_startup_command_sync_retry.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

SCRATCH = tempfile.mkdtemp(prefix="nilive-sync-retry-")
os.environ.update({
    "DATABASE_PATH": os.path.join(SCRATCH, "scratch.db"),
    "NERO_ENVIRONMENT": "production",
    "OWNER_ID": "999999999",
    "SECRET_KEY": "s" * 48,
    "DISCORD_TOKEN": "M" * 24 + "." + "A" * 6 + "." + "B" * 27,
})

import main  # noqa: E402


class StartupCommandSyncRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._sync = main.bot.tree.sync
        self._synced = getattr(main.bot, "_startup_commands_synced", False)
        main.bot._startup_commands_synced = False
        # The catalog writers touch the DB; they are not what is under test here.
        import utils.command_catalog as catalog
        self._invalidate, self._publish = (
            catalog.invalidate_runtime_catalog, catalog.publish_runtime_catalog)
        catalog.invalidate_runtime_catalog = AsyncMock()
        self._publisher = AsyncMock()
        catalog.publish_runtime_catalog = self._publisher

    async def asyncTearDown(self):
        import utils.command_catalog as catalog
        catalog.invalidate_runtime_catalog = self._invalidate
        catalog.publish_runtime_catalog = self._publish
        main.bot.tree.sync = self._sync
        main.bot._startup_commands_synced = self._synced

    async def test_transient_failure_is_retried_then_publishes(self):
        calls = {"n": 0}

        async def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("Discord API unavailable")
            return [object(), object()]

        main.bot.tree.sync = flaky
        synced = await main.sync_startup_commands_with_retry(delays=(0, 0))
        self.assertEqual(len(synced), 2)
        self.assertEqual(calls["n"], 2, "the first failure was not retried")
        self.assertTrue(main.bot._startup_commands_synced)
        self._publisher.assert_awaited_once()

    async def test_retries_are_bounded_and_the_error_propagates(self):
        calls = {"n": 0}

        async def always_fails():
            calls["n"] += 1
            raise RuntimeError("Discord API unavailable")

        main.bot.tree.sync = always_fails
        with self.assertRaises(RuntimeError):
            await main.sync_startup_commands_with_retry(attempts=3, delays=(0, 0))
        self.assertEqual(calls["n"], 3, "retry count is not bounded by attempts")
        self.assertFalse(main.bot._startup_commands_synced,
                         "a failed sync must never mark the tree as published")
        self._publisher.assert_not_awaited()

    async def test_default_attempt_budget_stays_small(self):
        # Guard against someone bumping this into a startup hang.
        self.assertGreaterEqual(main.COMMAND_SYNC_ATTEMPTS, 2)
        self.assertLessEqual(main.COMMAND_SYNC_ATTEMPTS, 5)
        self.assertLessEqual(sum(main.COMMAND_SYNC_RETRY_DELAYS), 15.0,
                             "startup would wait too long before giving up")

    async def test_already_synced_tree_is_not_resynced_by_a_retry(self):
        sync = AsyncMock(return_value=[object()])
        main.bot.tree.sync = sync
        self.assertEqual(len(await main.sync_startup_commands_with_retry(delays=(0, 0))), 1)
        self.assertIsNone(await main.sync_startup_commands_with_retry(delays=(0, 0)))
        sync.assert_awaited_once()

    async def test_one_shot_contract_is_unchanged(self):
        # Existing callers (the developer !sync path, the coalescing tests)
        # still get exactly one attempt per call.
        sync = AsyncMock(side_effect=RuntimeError("boom"))
        main.bot.tree.sync = sync
        with self.assertRaises(RuntimeError):
            await main.sync_startup_commands()
        self.assertEqual(sync.await_count, 1)

    async def test_on_ready_uses_the_retrying_sync(self):
        # The wiring, not just the helper: a transient failure during READY
        # must be retried rather than logged and forgotten.
        import inspect

        source = inspect.getsource(main.on_ready.callback
                                   if hasattr(main.on_ready, "callback") else main.on_ready)
        self.assertIn("sync_startup_commands_with_retry", source)


if __name__ == "__main__":
    unittest.main()
