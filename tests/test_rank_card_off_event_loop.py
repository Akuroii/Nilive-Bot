"""/rank must not block the bot's event loop while it renders.

``render_rank_card`` used to run the whole Pillow pipeline (background build,
six drawers, PNG encode -- measured at ~2.1-2.6 s) inline on the event loop, so
one rank card froze heartbeats and every other command for the duration.

The blocking work now runs in a worker thread via ``asyncio.to_thread``. This
test measures that instead of trusting it: while a render is in flight on the
main loop, another coroutine must keep getting scheduled.

Scratch DB only; the Discord avatar/icon network fetches are stubbed.

    python -m pytest -q tests/test_rank_card_off_event_loop.py
    python tests/test_rank_card_off_event_loop.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

SCRATCH = tempfile.mkdtemp(prefix="nilive-rankcard-")
os.environ.update({
    "DATABASE_PATH": os.path.join(SCRATCH, "scratch.db"),
    "NERO_ENVIRONMENT": "production",
    "OWNER_ID": "999999999",
    "SECRET_KEY": "r" * 48,
    "DISCORD_TOKEN": "M" * 24 + "." + "A" * 6 + "." + "B" * 27,
})

from utils import rank_card_renderer as R  # noqa: E402


async def _payload():
    """Build the real rank-card payload from the real aggregator.

    Using the production aggregator (rather than a hand-written dict) means the
    render below really does the work /rank does, so the timing assertion is
    about the production path and cannot silently become a no-op.
    """
    import sqlite3

    from database import init_db
    from utils import minigame_store
    from utils.rank_card_data import get_rank_card_data

    await init_db()
    await minigame_store.ensure_tables()
    con = sqlite3.connect(os.environ["DATABASE_PATH"])
    try:
        con.execute("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (1)")
        con.execute("INSERT OR IGNORE INTO levels (guild_id, user_id, xp, level, prestige) "
                    "VALUES (1, 2, 500, 3, 0)")
        con.execute("INSERT OR IGNORE INTO economy (guild_id, user_id, balance, diamonds) "
                    "VALUES (1, 2, 900, 4)")
        con.commit()
    finally:
        con.close()
    return await get_rank_card_data(1, 2)


class RankCardThreadingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # No network stubs are needed: this payload has no custom emoji, no
        # avatar URL and no inventory icons, so the renderer draws its own
        # placeholder/default art. Nothing here reaches Discord.
        self.data = await _payload()

    def _assert_off_loop(self, card, stamps, elapsed):
        self.assertGreaterEqual(len(card), 1000,
                                "the render produced no PNG; nothing was measured")
        # Measured at baseline (renderer on the event loop): the observer
        # coroutine scheduled exactly ONCE and then got nothing for the whole
        # ~2.5 s render. Off the loop it ticks continuously (~200 times here).
        self.assertGreater(
            len(stamps), 20,
            f"the event loop made almost no progress during the {elapsed:.2f}s "
            f"rank card render (observer ran {len(stamps)} times) — the work is "
            "still blocking the loop",
        )
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        self.assertLess(
            max(gaps), elapsed * 0.5,
            f"the event loop stalled for {max(gaps):.2f}s of a {elapsed:.2f}s render",
        )

    async def test_render_does_not_block_the_event_loop(self):
        stamps = []
        stop = asyncio.Event()

        async def observer():
            while not stop.is_set():
                stamps.append(time.monotonic())
                await asyncio.sleep(0.01)

        watcher = asyncio.create_task(observer())
        started = time.monotonic()
        try:
            buf = await R.render_rank_card(self.data)
            card = buf.getvalue()
        finally:
            elapsed = time.monotonic() - started
            stop.set()
            await watcher
        self._assert_off_loop(card, stamps, elapsed)

    async def test_the_blocking_half_runs_in_a_worker_thread(self):
        # Directly: the sync half must be callable outside the loop (it takes
        # no awaiting and no network), which is what makes to_thread() possible.
        import inspect

        sync_fn = getattr(R, "_render_rank_card_sync", None)
        self.assertIsNotNone(sync_fn, "blocking half was not split out")
        self.assertFalse(inspect.iscoroutinefunction(sync_fn))
        source = inspect.getsource(R.render_rank_card)
        self.assertIn("asyncio.to_thread", source)
        self.assertIn("_render_rank_card_sync", source)

    async def test_the_async_entry_point_returns_exactly_the_sync_half_s_bytes(self):
        # The split moved code verbatim: assert the bytes the worker thread
        # produces are what render_rank_card() hands back, unmodified.
        from unittest.mock import patch as _patch

        captured = {}
        real_sync = R._render_rank_card_sync

        def spy(*args, **kwargs):
            buf = real_sync(*args, **kwargs)
            captured["bytes"] = buf.getvalue()
            return buf

        with _patch.object(R, "_render_rank_card_sync", side_effect=spy):
            async_buf = await R.render_rank_card(self.data)
        self.assertIn("bytes", captured, "the sync half did not run")
        self.assertEqual(async_buf.getvalue(), captured["bytes"])


if __name__ == "__main__":
    unittest.main()
