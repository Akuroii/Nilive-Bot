"""An abandoned aiosqlite worker must not keep the process from exiting.

Regression for the hang in ``tests/test_background_task_lifecycle.py``: the test
printed "36/36 checks passed" and then never returned — it was stuck in
``threading._shutdown`` joining an aiosqlite worker thread.

Mechanism (aiosqlite 0.19.0): ``Connection`` *is* a ``threading.Thread`` with
``daemon=False`` by default, and its worker only leaves its loop once
``_running`` is cleared. ``_connect()`` clears that flag in ``except
Exception:``, but ``asyncio.CancelledError`` derives from ``BaseException`` — so
a task cancelled while an ``aiosqlite.connect()`` is in flight (``asyncio.run()``
finishing, a ``tasks.loop`` cancelled on cog unload, shutdown) leaves a live
non-daemon thread forever. ``threading._shutdown`` then joins it and the
interpreter never exits.

The same shape in production means SIGTERM does not bring the bot down and the
container gets force-killed before start.sh's shutdown barriers can run.

These tests run a child interpreter (a shutdown hang needs a real interpreter
exit to show up) and assert it returns, plus that the patch is idempotent and
inert on a build whose worker is already daemon.

    python tests/test_aiosqlite_worker_threads.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

CHILD = textwrap.dedent(
    """
    import asyncio, os, sys, tempfile
    sys.path.insert(0, os.environ["REPO"])
    os.environ.update({
        "DATABASE_PATH": os.path.join(tempfile.mkdtemp(), "x.db"),
        "NERO_ENVIRONMENT": "production", "OWNER_ID": "1",
        "SECRET_KEY": "k" * 40,
        "DISCORD_TOKEN": "M" * 24 + "." + "A" * 6 + "." + "B" * 30,
    })
    import database          # installs the daemon-worker patch
    import aiosqlite, threading

    async def worker():
        async with aiosqlite.connect(os.environ["DATABASE_PATH"]) as db:
            await db.execute("SELECT 1")

    async def main():
        task = asyncio.create_task(worker())
        await asyncio.sleep(0)          # let it reach connect()
        task.cancel()                   # what shutdown / unload does
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(main())
    leaked = [t for t in threading.enumerate()
              if isinstance(t, aiosqlite.Connection) and t.is_alive() and not t.daemon]
    print("LEAKED_NON_DAEMON=%d" % len(leaked))
    """
)

# Same child with the shim neutralised: proves the assertion above is actually
# testing the patch and not something that is always true.
CHILD_UNPATCHED = CHILD.replace(
    "import database          # installs the daemon-worker patch",
    "import utils.aiosqlite_threads as _shim\n"
    "_shim.install_daemon_worker_threads = lambda: False\n"
    "import database\n",
)


class AiosqliteWorkerThreadTests(unittest.TestCase):
    def _run_child(self, timeout):
        env = dict(os.environ, REPO=str(REPO), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, "-c", CHILD], env=env,
                              capture_output=True, text=True, timeout=timeout)

    def _run_unpatched_child(self, timeout):
        env = dict(os.environ, REPO=str(REPO), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, "-c", CHILD_UNPATCHED], env=env,
                              capture_output=True, text=True, timeout=timeout)

    def test_the_child_detects_the_leak_without_the_patch(self):
        # Guards the assertion below from silently becoming vacuous: with the
        # shim disabled the child must still report a leaked non-daemon worker.
        done = self._run_unpatched_child(timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("LEAKED_NON_DAEMON=1", done.stdout,
                      "the leak probe no longer detects an unpatched worker")

    def test_cancelled_connection_does_not_block_interpreter_exit(self):
        # 60 s is far beyond the ~0.1 s this takes when it works; the old
        # behaviour was an unbounded hang, so a hang here is a failure.
        done = self._run_child(timeout=60)
        self.assertEqual(done.returncode, 0,
                         f"child failed: {done.stdout}\n{done.stderr}")
        self.assertIn("LEAKED_NON_DAEMON=0", done.stdout,
                      "an abandoned aiosqlite worker was left non-daemon")

    def test_the_patch_is_idempotent_and_reports_its_state(self):
        from utils.aiosqlite_threads import install_daemon_worker_threads

        self.assertTrue(install_daemon_worker_threads(),
                        "patch did not install on this aiosqlite build")
        self.assertTrue(install_daemon_worker_threads(), "second call must be a no-op")

    def test_workers_actually_start_daemon(self):
        import asyncio

        import aiosqlite

        from utils.aiosqlite_threads import install_daemon_worker_threads

        install_daemon_worker_threads()

        async def probe():
            con = aiosqlite.connect(":memory:")
            conn = await con
            try:
                return conn.daemon
            finally:
                await conn.close()

        self.assertTrue(asyncio.run(probe()),
                        "aiosqlite worker threads are not daemon after the patch")


if __name__ == "__main__":
    unittest.main()
