"""SQLite backup verification and explicitly targeted restore helpers.

Restores are never wired into the running bot/dashboard. Operators must stop
both services, choose a destination explicitly, and pass confirm_stopped=True
(or --confirm-stopped in scripts/restore_backup.py).
"""
from __future__ import annotations

import os
import re
import contextlib
import json
import logging
import shutil
import stat
import uuid
import tempfile
from pathlib import Path

import aiosqlite

# SQLite sidecar suffixes that sit next to the live database file. A
# restore/download targeting ANY of these (or the database itself) could
# corrupt the running database, so they are protected identically.
LIVE_DATABASE_SUFFIXES = ("", "-wal", "-shm", "-journal")


class ProtectedLiveDatabaseError(ValueError):
    """A restore/download target resolved to the live database or a sidecar.

    Subclasses ValueError so existing invalid-target handling keeps working.
    Raised regardless of force/confirm_stopped: those flags must never be
    able to overwrite the live database through a restore path.
    """


# Sidecars a SQLite destination can have. Checked by type WITHOUT following links.
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class UnsafeSidecarError(ValueError):
    """A SQLite sidecar beside a destination is not safe to proceed past.

    Raised for a symlink (dangling, to an empty file or to a non-empty one),
    any other non-regular object, or a non-empty file that nothing proves is
    safe to drop. Subclasses ValueError; ``force`` never bypasses it.
    """


def assert_destination_sidecars_safe(dest, *, refuse_nonempty: bool) -> None:
    """Refuse a destination whose ``-wal``/``-shm``/``-journal`` is unsafe.

    Uses ``lstat`` only, so nothing is opened or followed and a dangling
    symlink counts as present. Anything that is not a plain regular file is
    refused; an unreadable entry is refused too (fail closed). With
    ``refuse_nonempty`` a regular sidecar holding data is refused as well,
    because SQLite would apply a stale ``-wal``/``-journal`` (or trust a stale
    ``-shm``) against the new main file. Empty regular files are harmless.
    """
    dest = str(dest)
    for suffix in SIDECAR_SUFFIXES:
        sidecar = dest + suffix
        try:
            info = os.lstat(sidecar)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            raise UnsafeSidecarError(
                f"Cannot inspect SQLite sidecar next to the destination: {sidecar} "
                f"({exc.strerror or exc}); move it aside or choose another destination"
            ) from None
        if not stat.S_ISREG(info.st_mode):
            raise UnsafeSidecarError(
                f"SQLite sidecar next to the destination is a symlink or not a regular "
                f"file: {sidecar}; move it aside or choose another destination")
        if refuse_nonempty and info.st_size > 0:
            raise UnsafeSidecarError(
                f"SQLite sidecar next to the destination: {sidecar}; "
                "move it aside or choose another destination")


def _normalized_absolute(path) -> str:
    return os.path.normpath(os.path.abspath(os.path.expanduser(str(path))))


def _resolved_literal(path) -> str:
    """Canonical path with symlinks resolved for existing components.

    Path.resolve(strict=False) resolves symlinked files AND symlinked
    parent directories, and still canonicalizes not-yet-existing tails
    (e.g. a ``-wal`` suffix or ``missing-dir/../nero.db`` traversal), so
    aliases cannot disguise the live path.
    """
    candidate = Path(os.path.expanduser(str(path)))
    try:
        return str(candidate.resolve(strict=False))
    except (OSError, RuntimeError):
        return os.path.realpath(str(candidate))


def resolve_live_db_path(live_db_path=None) -> str:
    """The live database path: explicit override, else db_config, else env."""
    if live_db_path:
        return str(live_db_path)
    try:
        from utils.db_config import DB_PATH as configured_path
        if configured_path:
            return str(configured_path)
    except Exception:
        pass
    return os.getenv("DATABASE_PATH", "/app/data/nero.db")


def live_database_protected_paths(live_db_path=None) -> frozenset:
    """Normalized+resolved spellings of the live DB and every sidecar."""
    live = resolve_live_db_path(live_db_path)
    protected = set()
    for suffix in LIVE_DATABASE_SUFFIXES:
        candidate = live + suffix
        protected.add(os.path.normcase(_normalized_absolute(candidate)))
        protected.add(os.path.normcase(_resolved_literal(candidate)))
    return frozenset(protected)


def assert_destination_not_live_database(target, *, live_db_path=None) -> str:
    """Return the normalized absolute target, or raise ProtectedLiveDatabaseError.

    The comparison runs on both the lexically-normalized absolute path and
    the symlink-resolved path, so direct paths, relative paths, ``..``
    traversal, symlinked directories/files, and sidecar filenames
    (``-wal``/``-shm``/``-journal``) are all caught. Legitimate targets
    (a separate staging/restored directory) are unaffected.
    """
    live = resolve_live_db_path(live_db_path)
    candidates = {
        os.path.normcase(_normalized_absolute(target)),
        os.path.normcase(_resolved_literal(target)),
    }
    if candidates & live_database_protected_paths(live):
        raise ProtectedLiveDatabaseError(
            f"Refusing to write to the live database path or a SQLite sidecar: "
            f"{target} (live database: {live}). "
            f"Restore/download to a separate staging directory instead; "
            f"this protection cannot be bypassed with force.")
    return _normalized_absolute(target)


async def verify_sqlite_database(path: str) -> dict:
    """Run SQLite's integrity check against a read-only database connection."""
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"Database not found: {source}")
    uri = source.resolve().as_uri() + "?mode=ro"
    async with aiosqlite.connect(uri, uri=True, timeout=10) as db:
        rows = await (await db.execute("PRAGMA integrity_check")).fetchall()
    results = [str(row[0]) for row in rows]
    return {"ok": results == ["ok"], "results": results}


def _fsync_directory(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_journal(journal: str, state: dict) -> None:
    """Atomically write the restore journal via a unique O_EXCL temp file, so a
    symlink planted at a predictable name is never followed."""
    fd, tmp = tempfile.mkstemp(prefix=".nilive-journal-", suffix=".tmp",
                               dir=os.path.dirname(journal))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, journal)
    finally:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass


def _load_trusted_journal(dest: str, journal: str) -> dict:
    """Read a restore journal, accepting only what restore itself writes.

    The journal decides what gets moved and deleted, so ``rollback_dir`` must be
    a real directory, directly beside ``dest``, named for ``dest``. Anything
    else raises before any file is touched.
    """
    def reject(reason: str):
        raise RuntimeError(
            f"Untrusted restore journal ({reason}): {journal}. Nothing was "
            "changed; inspect it and the destination folder by hand.")

    if os.path.islink(journal) or not os.path.isfile(journal):
        reject("not a regular file")
    try:
        with open(journal, encoding="utf-8") as handle:
            state = json.load(handle)
    except (ValueError, RecursionError):
        reject("unreadable JSON")
    if not isinstance(state, dict) or state.get("destination") != dest:
        reject("destination mismatch")
    if state.get("phase") not in ("prepared", "committed"):
        reject("unknown phase")
    rollback_dir = state.get("rollback_dir")
    if not isinstance(rollback_dir, str):
        reject("rollback_dir missing")
    name = os.path.basename(rollback_dir)
    expected = re.escape(f".{os.path.basename(dest)}.restore-") + "[0-9a-f]{32}"
    # Exact string comparison: no traversal, relative or alternative spellings.
    if (not re.fullmatch(expected, name)
            or rollback_dir != os.path.join(os.path.dirname(dest), name)):
        reject("rollback_dir is not this destination's rollback directory")
    if os.path.lexists(rollback_dir):
        if os.path.islink(rollback_dir) or not os.path.isdir(rollback_dir):
            reject("rollback_dir is not a real directory")
        for suffix in ("", "-wal", "-shm", "-journal"):
            saved = os.path.join(rollback_dir, "main" + suffix)
            if os.path.lexists(saved) and (
                    os.path.islink(saved) or not os.path.isfile(saved)):
                reject("rollback file is not a regular file")
    return state


@contextlib.contextmanager
def _restore_lock(directory: str):
    """One restore per destination folder. An flock on the folder itself adds no
    file to plant or delete, and the kernel drops it if the process dies."""
    import fcntl  # Unix only; imported here so the module still loads elsewhere

    fd = os.open(directory, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"Another restore is running in {directory}") from None
        yield
    finally:
        os.close(fd)


def _recover_interrupted_restore(dest: str) -> None:
    """Roll back a process-killed restore before starting another one.

    The journal is untrusted even when well formed (``phase`` can be edited), so
    recovery only renames: it never deletes or overwrites a database file. A file
    in the way is set aside in the rollback directory, and that directory is kept
    whenever it still holds anything.
    """
    journal = dest + ".restore-journal.json"
    if not os.path.lexists(journal):
        return
    state = _load_trusted_journal(dest, journal)
    rollback_dir = state["rollback_dir"]

    def set_aside(suffix: str) -> None:
        if os.path.lexists(dest + suffix):
            os.rename(dest + suffix, os.path.join(
                rollback_dir, f"displaced-{uuid.uuid4().hex}{suffix}"))

    if state["phase"] == "prepared" and os.path.isdir(rollback_dir):
        def saved(suffix: str) -> str:
            return os.path.join(rollback_dir, "main" + suffix)

        # Old main still saved: whatever sits at dest belongs to a newer file
        # and must not be paired with the old one. Main goes back first, so a
        # rerun after a second kill never sets aside restored sidecars.
        if os.path.exists(saved("")):
            for suffix in ("-wal", "-shm", "-journal", ""):
                set_aside(suffix)
            os.rename(saved(""), dest)
        for suffix in ("-wal", "-shm", "-journal"):
            if os.path.exists(saved(suffix)):
                set_aside(suffix)
                os.rename(saved(suffix), dest + suffix)
        _fsync_directory(os.path.dirname(dest))
    os.remove(journal)
    if os.path.isdir(rollback_dir):
        try:
            os.rmdir(rollback_dir)  # succeeds only when empty
        except OSError:
            logging.getLogger(__name__).warning(
                "Restore recovery kept earlier database files in %s; "
                "remove it by hand once checked", rollback_dir)


async def restore_sqlite_database(source: str, destination: str, *,
                                  force: bool = False,
                                  confirm_stopped: bool = False,
                                  live_db_path=None) -> dict:
    """Verify and restore with rollback files for main, WAL, SHM and journal.

    Nothing at the destination is touched before both integrity checks pass.
    Immediately before replacement, all old files are atomically moved
    (not deleted) into a rollback directory. Any pre-replace exception leaves
    them in place; any replacement exception restores them. A JSON journal lets
    the next invocation recover a process killed in that small critical window.

    The destination may never be the live database or one of its SQLite
    sidecars (``-wal``/``-shm``/``-journal``), under any spelling/symlink,
    and ``force`` cannot bypass that check. Restore to a separate staging
    directory, inspect it, then stop services and move it into place
    manually if that is really what you intend.
    """
    # Live-database protection FIRST, before force/confirm handling and
    # before anything touches the filesystem at the destination.
    dest = assert_destination_not_live_database(destination, live_db_path=live_db_path)
    src = os.path.abspath(source)
    if src == dest:
        raise ValueError("Source and destination must be different paths")
    if os.path.exists(dest) and os.path.samefile(src, dest):
        raise ValueError("Source and destination refer to the same file")
    if not confirm_stopped:
        raise RuntimeError("Stop the bot and dashboard before restoring; then pass confirm_stopped=True")
    if os.path.exists(dest) and not force:
        raise FileExistsError(f"Destination exists: {dest} (pass force=True to replace it)")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with _restore_lock(os.path.dirname(dest)):
        return await _restore_locked(src, dest, destination, force, live_db_path)


async def _restore_locked(src: str, dest: str, destination: str, force: bool,
                          live_db_path) -> dict:
    _recover_interrupted_restore(dest)
    # Sidecars are judged before any database is opened. With a main file in
    # place they belong to the database being replaced (moved to the rollback
    # directory below); with none, a non-empty one is an orphan nothing proves
    # safe to drop. Symlinks and other objects are never accepted.
    assert_destination_sidecars_safe(dest, refuse_nonempty=not os.path.lexists(dest))

    source_check = await verify_sqlite_database(src)
    if not source_check["ok"]:
        raise RuntimeError(f"Source backup failed integrity_check: {source_check['results']}")

    fd, temp_path = tempfile.mkstemp(prefix=".nilive-restore-", suffix=".db",
                                     dir=os.path.dirname(dest))
    os.close(fd)
    rollback_dir = os.path.join(os.path.dirname(dest),
                                f".{os.path.basename(dest)}.restore-{uuid.uuid4().hex}")
    journal = dest + ".restore-journal.json"
    moved: list[str] = []
    replaced = False
    try:
        async with aiosqlite.connect(src) as source_db:
            async with aiosqlite.connect(temp_path) as target_db:
                await source_db.backup(target_db)
        restored_check = await verify_sqlite_database(temp_path)
        if not restored_check["ok"]:
            raise RuntimeError(f"Restored database failed integrity_check: {restored_check['results']}")
        with open(temp_path, "rb") as restored_file:
            os.fsync(restored_file.fileno())

        # Re-check: the destination may have changed while we were copying.
        assert_destination_not_live_database(destination, live_db_path=live_db_path)
        if not force and os.path.lexists(dest):
            raise FileExistsError(f"Destination exists: {dest} (pass force=True to replace it)")
        assert_destination_sidecars_safe(dest, refuse_nonempty=not os.path.lexists(dest))

        os.mkdir(rollback_dir, 0o700)
        # Journal BEFORE the first rename: a kill between any two file moves is
        # recoverable, and files not yet moved simply remain at the destination.
        state = {"destination": dest, "rollback_dir": rollback_dir,
                 "phase": "prepared"}
        _write_journal(journal, state)
        _fsync_directory(os.path.dirname(dest))
        for suffix in ("-wal", "-shm", "-journal", ""):
            old = dest + suffix
            if os.path.exists(old):
                saved = os.path.join(rollback_dir, "main" + suffix)
                os.replace(old, saved)
                moved.append(old)
        os.replace(temp_path, dest)
        replaced = True
        _fsync_directory(os.path.dirname(dest))
        # Once the new main file is durable, record that rollback is no longer
        # desired before deleting any part of the old file set.
        state["phase"] = "committed"
        _write_journal(journal, state)
        _fsync_directory(os.path.dirname(dest))
        shutil.rmtree(rollback_dir)
        os.remove(journal)
        _fsync_directory(os.path.dirname(dest))
        return restored_check
    except BaseException:
        if not replaced:
            # Restore every old file, including destination sidecars, even when
            # os.replace itself was the operation that failed.
            for suffix in ("-wal", "-shm", "-journal", ""):
                saved = os.path.join(rollback_dir, "main" + suffix)
                target = dest + suffix
                if os.path.exists(saved):
                    os.rename(saved, target)
                elif suffix == "" and moved and not os.path.exists(target):
                    # Defensive: never leave the destination main file missing.
                    raise RuntimeError("Destination rollback file is missing")
            if moved or os.path.isdir(rollback_dir):
                _fsync_directory(os.path.dirname(dest))
                shutil.rmtree(rollback_dir, ignore_errors=True)
                try:
                    os.remove(journal)
                except FileNotFoundError:
                    pass
        raise
    finally:
        try:
            os.remove(temp_path)
        except FileNotFoundError:
            pass
