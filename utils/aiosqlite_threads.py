"""Make aiosqlite's per-connection worker threads daemon threads.

Why this exists
---------------
Every ``aiosqlite.connect()`` starts a dedicated worker thread, because the
``sqlite3`` module cannot share a connection across threads. In the pinned
``aiosqlite==0.19.0`` that thread is a plain
``threading.Thread`` (``Connection`` *is* the Thread subclass), so its ``daemon``
flag defaults to ``False``.

A non-daemon thread keeps the interpreter alive at exit: CPython joins every
one of them during ``threading._shutdown()``. And an aiosqlite worker only
leaves its loop when ``Connection._running`` becomes ``False``, which 0.19 sets
inside ``_connect``'s ``except Exception`` block. ``asyncio.CancelledError``
inherits from ``BaseException``, not ``Exception``, so a task that is cancelled
while an ``aiosqlite.connect()`` is in flight — exactly what happens when
``asyncio.run()`` ends, when a ``tasks.loop`` task is cancelled on cog unload,
or on shutdown — leaves the connection with ``_running = True`` and its worker
thread alive forever.

The visible symptom is a process that has finished all of its work and then
never exits: ``python tests/test_background_task_lifecycle.py`` printed
"36/36 checks passed" and then sat at ``threading._shutdown`` until it was
killed. In production the same shape means the bot does not exit on SIGTERM,
so ``start.sh``/Railway end up force-killing the container instead of letting
the shutdown barriers run.

Marking the worker daemon at start is the smallest change that removes the
hang without touching aiosqlite's behaviour while the process is running: a
daemon thread is still joined only while it is alive, but it no longer prevents
interpreter exit once the main thread is done. It is applied by wrapping
``Connection.start`` (the thread can only be made daemon before it starts —
``Thread.daemon = ...`` raises ``RuntimeError`` on an active thread).

This is deliberately a no-op on any aiosqlite version where the worker is
already daemon or is not a Thread subclass, and it never changes what is
executed — only whether an abandoned worker can block process exit.
"""
from __future__ import annotations

import threading

_applied = False


def install_daemon_worker_threads() -> bool:
    """Make future ``aiosqlite`` worker threads daemon. Idempotent.

    Returns True when the patch is in place (or was already), False when this
    aiosqlite build does not use a ``Thread`` subclass and needs nothing.
    """
    global _applied
    if _applied:
        return True

    try:
        import aiosqlite
    except Exception:  # pragma: no cover - aiosqlite is a hard dependency
        return False

    connection_cls = getattr(aiosqlite, "Connection", None)
    if not isinstance(connection_cls, type) or not issubclass(connection_cls, threading.Thread):
        # Newer aiosqlite builds keep the worker in a separate Thread attribute
        # and stop it from __del__; nothing to do here.
        _applied = True
        return False
    if getattr(connection_cls, "_nero_daemon_workers", False):
        _applied = True
        return True

    original_start = connection_cls.start

    def start(self, *args, **kwargs):
        try:
            self.daemon = True
        except (AttributeError, RuntimeError):
            # Already running (or an implementation that forbids the flag):
            # leave it alone — this is an exit-time hardening, never a hard
            # requirement for the connection to work.
            pass
        return original_start(self, *args, **kwargs)

    connection_cls.start = start
    connection_cls._nero_daemon_workers = True
    _applied = True
    return True


__all__ = ["install_daemon_worker_threads"]
