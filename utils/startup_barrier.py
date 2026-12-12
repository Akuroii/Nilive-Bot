import os
import sys
import sqlite3
import stat
from contextlib import closing
from datetime import datetime, timezone

if __name__ == "__main__":
    # start.sh has already changed into the same app directory as main.py.
    from dotenv import find_dotenv, load_dotenv
    load_dotenv(find_dotenv(usecwd=True))

from utils.db_config import DB_PATH


def _database_file():
    if sys.platform != "linux" or not DB_PATH or DB_PATH == ":memory:" or DB_PATH.startswith("file:"):
        sys.exit("FATAL: bot startup requires a local Linux SQLite file (not a URI or memory DB)")
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    return DB_PATH


def reserve_bot_database():
    """Keep one Linux flock on the actual DB inode until process exit.

    On local Linux filesystems flock is independent of SQLite's POSIX byte
    locks. Opening a separate connection (including the dashboard) is fine.
    The supervisor passes *its open file description*, not permission to
    bypass the lock. Revalidate the file and acquire even on inherited FDs.
    Never LOCK_UN in a child: that would also release the parent's lock.
    """
    try:
        path = _database_file()
        import fcntl
        if os.environ.get('_NILIVE_SUPERVISOR_FD') == '9':
            fd = 9
        else:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        os.set_inheritable(fd, False)  # no leak to subprocesses of the bot
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, os.stat(path)):
            sys.exit("FATAL: bot reservation is not for the configured SQLite file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"FATAL: another bot or supervisor already owns {DB_PATH}; refusing to start")
    except (OSError, ImportError) as exc:
        sys.exit(f"FATAL: cannot reserve bot database {DB_PATH}: {exc}")


def run_barrier(db_path: str = DB_PATH) -> bool:
    """
    Startup Barrier: ensures database connectivity and fail-closed synchronization
    readiness state before service launch and immediately upon process termination.

    Invariants guaranteed upon clean exit:
    1. Database schema exists and is accessible.
    2. guilds_synced = '0' (persisted authorization disabled).
    3. bot_sync_lease is purged, ensuring no stale lease can be honored.
    """
    try:
        # Ensure parent directory exists
        db_dir = os.path.dirname(os.path.abspath(db_path))
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)

        now = datetime.now(timezone.utc).isoformat()
        # sqlite3's own context manager only commits; closing() actually releases the connection.
        with closing(sqlite3.connect(db_path, timeout=10.0)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bot_guilds (
                    guild_id        INTEGER PRIMARY KEY,
                    name            TEXT NOT NULL DEFAULT 'Unknown Server',
                    icon            TEXT,
                    owner_id        INTEGER DEFAULT 0,
                    member_count    INTEGER DEFAULT 0,
                    synced_at       TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bot_sync_state (
                    key             TEXT PRIMARY KEY,
                    value           TEXT,
                    updated_at      TEXT NOT NULL
                )
            """)

            # Invalidate readiness
            conn.execute("""
                INSERT INTO bot_sync_state (key, value, updated_at)
                VALUES ('guilds_synced', '0', ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = '0',
                    updated_at = excluded.updated_at
            """, (now,))

            # Purge any existing lease timestamp
            conn.execute("DELETE FROM bot_sync_state WHERE key = 'bot_sync_lease'")
            conn.commit()

        print(f"[BARRIER] Successfully initialized barrier at {db_path} (guilds_synced='0', lease purged)")
        return True
    except Exception as e:
        print(f"[BARRIER] FATAL: Startup barrier failed on {db_path}: {e}", file=sys.stderr)
        return False


def main():
    if sys.argv[1:] == ['--database-path']:
        print(_database_file())
        return
    reserve_bot_database()  # before any change to the live owner's authorization
    success = run_barrier()
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
