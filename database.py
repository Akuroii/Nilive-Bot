import aiosqlite
import asyncio
from datetime import datetime, timezone
from enum import Enum
import os
import re
import sqlite3
import sys

from utils.db_config import DB_PATH, NERO_ENVIRONMENT

# aiosqlite 0.19's worker thread is a non-daemon threading.Thread. A task
# cancelled mid-``aiosqlite.connect()`` (asyncio.run() ending, a tasks.loop
# cancelled on cog unload, shutdown) leaves that worker alive because
# CancelledError is a BaseException, not the Exception its cleanup catches --
# and a non-daemon thread keeps the interpreter from exiting. Marking the
# worker daemon at start removes that hang without changing any query
# behaviour. Installed here because every process (bot, dashboard, tests)
# imports this module before opening a connection.
from utils.aiosqlite_threads import install_daemon_worker_threads
install_daemon_worker_threads()

# SECURITY FIX: OWNER_DISCORD_ID previously had a hardcoded fallback —
# anyone deploying from this source without setting OWNER_ID got a
# working bot that silently granted dashboard owner access to whatever
# Discord account that literal ID belonged to. Now required; the
# process refuses to start rather than boot with a wrong or absent
# owner. If this is your own existing deploy, set OWNER_ID to your
# Discord user ID (it was previously hardcoded to 704453350384730237)
# as an env var before redeploying.
#
# OWNER / DEV TIERS (see utils/owner_ids.py): OWNER_ID = the bot's real owner(s),
# DEV_ID = the developer(s). Both accept one ID or a comma-separated list. When DEV_ID
# is unset, the OWNER_ID value(s) are also the developer(s) (pre-existing behavior).
from utils.owner_ids import OwnerConfigError, load_tiers, parse_id_list

try:
    OWNER_DISCORD_IDS, DEV_DISCORD_IDS = load_tiers(os.environ)
    # "Only Server Owner" (command_toggles.owner_only) is the one deliberate
    # exception to the OWNER_ID/DEV_ID-share-privileges rule above: it must
    # NEVER widen to OWNER_ID when DEV_ID is unset, so it reads DEV_ID
    # explicitly here rather than using DEV_DISCORD_IDS (which falls back to
    # OWNER_DISCORD_IDS by design for everything else in Nero). Empty when
    # DEV_ID is unset — meaning only the real guild owner qualifies then.
    # Same validation as OWNER_ID/DEV_ID (parse_id_list), so a malformed
    # DEV_ID still fails startup below, it is never silently ignored.
    ONLY_OWNER_DEV_IDS = frozenset(parse_id_list(os.environ.get("DEV_ID", ""), "DEV_ID"))
except OwnerConfigError as _owner_cfg_err:
    print("=" * 60)
    print(f"FATAL: {_owner_cfg_err}.")
    print("  -> Set OWNER_ID to the bot owner's Discord user ID as an env var")
    print("     (a comma-separated list is allowed). DEV_ID is optional and")
    print("     takes the developer's Discord user ID the same way.")
    print("  -> This used to default to a hardcoded ID baked into the")
    print("     source — that fallback has been removed for security.")
    print("=" * 60)
    sys.exit(1)
# Backward-compatible single-ID name: the first OWNER_ID entry.
OWNER_DISCORD_ID = OWNER_DISCORD_IDS[0]
# Everyone with bot-wide trust (guild-blind dashboard bypass, backups, Discord owner-only
# commands). Developer-only operator actions use DEV_DISCORD_IDS instead.
TRUSTED_DISCORD_IDS = frozenset(OWNER_DISCORD_IDS) | frozenset(DEV_DISCORD_IDS)
# OWNER_ID entries that are NOT developers get a visible 'owner' row in each server's
# dashboard Access page. Developers stay hidden (guild-blind bypass, never a row), so with
# DEV_ID unset this is empty and nothing changes for an existing deploy.
VISIBLE_OWNER_IDS = tuple(i for i in OWNER_DISCORD_IDS if i not in DEV_DISCORD_IDS)


LEVELING_CONFIG_BASELINE_MIGRATION = "message-xp-10s-spam-window-20s-v1"
# Separate one-shot marker: databases that already recorded the baseline marker
# above must still receive this threshold migration exactly once.
LEVELING_SPAM_THRESHOLD_MIGRATION = "spam-threshold-legacy-default-3-to-10-v1"
LEVELING_CONFIG_CREATE_SQL = """
    CREATE TABLE IF NOT EXISTS leveling_config (
        guild_id                 INTEGER PRIMARY KEY,
        message_xp_enabled       INTEGER NOT NULL DEFAULT 1,
        xp_per_word              INTEGER DEFAULT 1,
        xp_min_per_message       INTEGER DEFAULT 5,
        xp_max_per_message       INTEGER DEFAULT 50,
        xp_cooldown_seconds      INTEGER DEFAULT 10,
        voice_xp_enabled         INTEGER DEFAULT 1,
        voice_xp_per_minute      INTEGER DEFAULT 3,
        voice_require_unmuted    INTEGER DEFAULT 1,
        voice_farming_guard      INTEGER DEFAULT 1,
        spam_detection_enabled   INTEGER DEFAULT 1,
        spam_threshold           INTEGER DEFAULT 10,
        spam_window_seconds      INTEGER DEFAULT 20,
        -- Deprecated storage only: preserve historical values, but the runtime
        -- now applies the incident-based divisor and rolling cap below.
        spam_xp_penalty          INTEGER DEFAULT 10,
        spam_xp_penalty_divisor  INTEGER DEFAULT 1000,
        levelup_announce         INTEGER DEFAULT 1,
        levelup_channel_id       INTEGER,
        levelup_message          TEXT,
        levelup_embed_data       TEXT,
        remove_old_reward_role   INTEGER DEFAULT 0,
        updated_at               TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
"""


async def migrate_leveling_config(db):
    """Bring the Leveling config schema and legacy baselines forward once.

    The marker makes the data migration one-shot: existing rows receive the
    approved cooldown/window baselines exactly once, while later bot/dashboard
    startups never overwrite subsequent administrator edits.

    Architecture note (intentional): the legacy ``enabled`` column is no longer
    a master Leveling switch. It is renamed to ``message_xp_enabled`` and its
    stored value is carried over unchanged, but it now gates Message XP only.
    Voice XP, missions, events, minigames, tags and claims are independent XP
    sources with their own switches. This migration deliberately does not copy
    a legacy ``enabled=0`` into any other setting and the global gate is not
    restored.

    A NULL legacy ``enabled`` (the column was nullable) is normalized to 1, the
    value the runtime already treated it as, so the NOT NULL rebuild cannot fail
    and abort init_db().

    Separately and once (its own marker), ``spam_threshold`` is moved from the
    old default of 3 to the new default of 10 only where the stored value is
    still exactly 3. Any other (administrator-customized) value is preserved.
    The SQL default for spam_threshold is 10 for future rows; any table rebuild
    copies existing per-guild values verbatim.
    """
    await db.execute("BEGIN IMMEDIATE")
    try:
        await db.execute(LEVELING_CONFIG_CREATE_SQL)
        cursor = await db.execute("PRAGMA table_info(leveling_config)")
        columns = {row[1] for row in await cursor.fetchall()}

        if "message_xp_enabled" not in columns and "enabled" in columns:
            await db.execute(
                "ALTER TABLE leveling_config RENAME COLUMN enabled TO message_xp_enabled")
            columns.remove("enabled")
            columns.add("message_xp_enabled")
        elif "message_xp_enabled" not in columns:
            await add_column_if_missing(db, 'leveling_config', 'message_xp_enabled', 'INTEGER NOT NULL DEFAULT 1')
            columns.add("message_xp_enabled")
        elif "enabled" in columns:
            # Defensive support for a partial rollout that briefly stored both.
            await db.execute("""
                UPDATE leveling_config SET message_xp_enabled=enabled
                WHERE enabled IS NOT NULL
            """)
            await db.execute("ALTER TABLE leveling_config DROP COLUMN enabled")
            columns.remove("enabled")

        # Legacy ``enabled`` was nullable and the runtime read NULL as ON (the
        # default). Normalize it before any NOT NULL table rebuild below.
        await db.execute(
            "UPDATE leveling_config SET message_xp_enabled=1 "
            "WHERE message_xp_enabled IS NULL")

        if "spam_window_seconds" not in columns:
            await add_column_if_missing(db, 'leveling_config', 'spam_window_seconds', 'INTEGER DEFAULT 20')
            columns.add("spam_window_seconds")
        if "spam_xp_penalty_divisor" not in columns:
            await add_column_if_missing(db, 'leveling_config', 'spam_xp_penalty_divisor', 'INTEGER DEFAULT 1000')
            columns.add("spam_xp_penalty_divisor")
        # Voice-farming guard (alone / deafened / AFK). Additive: existing
        # rows get 1 (ON) from the column default, i.e. the pre-existing
        # always-blocked behaviour, so an upgrade changes nothing by itself.
        if "voice_farming_guard" not in columns:
            await add_column_if_missing(db, 'leveling_config', 'voice_farming_guard', 'INTEGER DEFAULT 1')
            columns.add("voice_farming_guard")
        # Keep the old fixed-penalty column as inert compatibility storage.
        # Its value has no safe/arbitrary mapping to the new incident divisor;
        # the listener and Dashboard never read or write it.

        # SQLite cannot alter an existing column's DEFAULT. Rebuild only when
        # a legacy default is still present so direct inserts on an upgraded
        # database use the same baseline as fresh databases and Dashboard saves.
        cursor = await db.execute("PRAGMA table_info(leveling_config)")
        schema = await cursor.fetchall()
        defaults = {row[1]: row[4] for row in schema}
        wanted_defaults = {
            "xp_cooldown_seconds": "10",
            "spam_threshold": "10",
            "spam_window_seconds": "20",
            "spam_xp_penalty_divisor": "1000",
        }
        if any(str(defaults.get(name)) != value
               for name, value in wanted_defaults.items()):
            await db.execute(
                "ALTER TABLE leveling_config RENAME TO leveling_config_legacy")
            await db.execute(LEVELING_CONFIG_CREATE_SQL)
            old_cursor = await db.execute(
                "PRAGMA table_info(leveling_config_legacy)")
            old_columns = {row[1] for row in await old_cursor.fetchall()}
            new_cursor = await db.execute(
                "PRAGMA table_info(leveling_config)")
            new_columns = [row[1] for row in await new_cursor.fetchall()]
            shared = [name for name in new_columns if name in old_columns]
            names = ", ".join(f'"{name}"' for name in shared)
            await db.execute(
                f"INSERT INTO leveling_config ({names}) "
                f"SELECT {names} FROM leveling_config_legacy")
            await db.execute("DROP TABLE leveling_config_legacy")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_config_migrations (
                migration_name TEXT PRIMARY KEY,
                applied_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor = await db.execute(
            "SELECT 1 FROM leveling_config_migrations WHERE migration_name=?",
            (LEVELING_CONFIG_BASELINE_MIGRATION,))
        if not await cursor.fetchone():
            # These two baselines are intentionally migrated for every existing
            # guild exactly once. spam_threshold is handled by its own marker
            # below (legacy default 3 -> 10 only; custom values are kept).
            await db.execute("""
                UPDATE leveling_config
                   SET xp_cooldown_seconds = 10,
                       spam_window_seconds = 20,
                       updated_at = CURRENT_TIMESTAMP
            """)
            await db.execute(
                "INSERT INTO leveling_config_migrations (migration_name) VALUES (?)",
                (LEVELING_CONFIG_BASELINE_MIGRATION,))

        cursor = await db.execute(
            "SELECT 1 FROM leveling_config_migrations WHERE migration_name=?",
            (LEVELING_SPAM_THRESHOLD_MIGRATION,))
        if not await cursor.fetchone():
            # 3 was the old schema default, not a deliberate choice, and with
            # the 20s window it would flag ordinary chatting. Only rows still
            # at exactly 3 move to the new default; every other value is kept.
            await db.execute("""
                UPDATE leveling_config
                   SET spam_threshold = 10,
                       updated_at = CURRENT_TIMESTAMP
                 WHERE spam_threshold = 3
            """)
            await db.execute(
                "INSERT INTO leveling_config_migrations (migration_name) VALUES (?)",
                (LEVELING_SPAM_THRESHOLD_MIGRATION,))

        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def add_column_if_missing(db, table, column, ddl):
    """Add an additive column, tolerating only a verified concurrent winner.

    Identifiers and definitions are internal schema constants, not user input.
    A duplicate-column error is accepted only after the schema confirms the
    intended column exists; all other database errors are propagated.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*", column):
        raise ValueError("invalid schema identifier")
    async def present():
        cursor = await db.execute(f'PRAGMA table_info("{table}")')
        return column in {row[1] for row in await cursor.fetchall()}
    if await present():
        return False
    try:
        await db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {ddl}')
        return True
    except sqlite3.OperationalError as exc:
        if "duplicate column name" not in str(exc).lower() or not await present():
            raise
        return False


# reaction_roles used to be keyed by PRIMARY KEY (message_id, role_id), which made it
# impossible to put the same role on two Studio buttons. SQLite cannot drop a primary
# key, so databases created before this change are rebuilt once by
# migrate_reaction_roles(). Fresh databases get this shape directly.
REACTION_ROLES_CREATE_SQL = """
    CREATE TABLE {name} (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id         INTEGER,
        channel_id       INTEGER,
        message_id       INTEGER,
        button_label     TEXT,
        button_emoji     TEXT,
        button_color     TEXT DEFAULT 'blurple',
        role_id          INTEGER,
        booster_only     INTEGER DEFAULT 0,
        required_role_id INTEGER DEFAULT NULL,
        row_index        INTEGER DEFAULT 0,
        button_index     INTEGER DEFAULT 0,
        custom_id        TEXT DEFAULT NULL
    )
"""
# The /rr command inserts rows with no custom_id and relies on INSERT OR REPLACE to
# replace a repeated role. This partial index keeps that behaviour for those rows
# while Studio rows (always given a custom_id) may repeat a role.
REACTION_ROLES_LEGACY_UNIQUE_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_reaction_roles_legacy_unique "
    "ON reaction_roles(message_id, role_id) WHERE custom_id IS NULL")


async def migrate_reaction_roles(db_path=None) -> bool:
    """Rebuild a legacy reaction_roles table once; True if a rebuild happened.

    The rebuild runs in a single BEGIN IMMEDIATE transaction: it either completes
    with every row copied (row counts are compared before the old table is
    dropped) or rolls back, leaving the original table untouched. The shape is
    re-checked after the write lock is held, so the bot and the dashboard
    starting together migrate exactly once. Never deletes or edits row data.
    """
    async def columns(db, table):
        cursor = await db.execute(f'PRAGMA table_info("{table}")')
        return [row[1] for row in await cursor.fetchall()]

    async with aiosqlite.connect(db_path or DB_PATH, timeout=30, isolation_level=None) as db:
        if not await columns(db, "reaction_roles"):
            return False
        await db.execute("BEGIN IMMEDIATE")
        try:
            old_columns = await columns(db, "reaction_roles")
            rebuilt = "id" not in old_columns
            if rebuilt:
                await db.execute("DROP TABLE IF EXISTS reaction_roles_rebuild")
                await db.execute(REACTION_ROLES_CREATE_SQL.format(name="reaction_roles_rebuild"))
                shared = [c for c in await columns(db, "reaction_roles_rebuild") if c in old_columns]
                names = ", ".join(f'"{c}"' for c in shared)
                await db.execute(
                    f"INSERT INTO reaction_roles_rebuild ({names}) "
                    f"SELECT {names} FROM reaction_roles ORDER BY rowid")
                counts = []
                for table in ("reaction_roles", "reaction_roles_rebuild"):
                    cursor = await db.execute(f"SELECT COUNT(*) FROM {table}")
                    counts.append((await cursor.fetchone())[0])
                if counts[0] != counts[1]:
                    raise RuntimeError(f"reaction_roles rebuild copied {counts[1]} of {counts[0]} rows")
                await db.execute("DROP TABLE reaction_roles")
                await db.execute("ALTER TABLE reaction_roles_rebuild RENAME TO reaction_roles")
            await db.execute(REACTION_ROLES_LEGACY_UNIQUE_SQL)
            await db.execute("COMMIT")
        except BaseException:
            await db.execute("ROLLBACK")
            raise
    return rebuilt


async def init_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)

    async with aiosqlite.connect(DB_PATH) as db:

        # PERFORMANCE FIX (dark-fixes pass #1): every cog/route in this
        # project opens a brand-new aiosqlite connection per query
        # (dozens of call sites, by design). SQLite's default
        # rollback-journal mode serializes ALL readers behind a
        # writer, so under real concurrent load (message XP + voice XP
        # ticks + dashboard requests landing at once) that
        # connection-churn pattern starts throwing "database is
        # locked" errors. WAL mode lets readers proceed while a writer
        # holds the lock — set once here, since WAL IS a persistent,
        # file-level setting: every subsequent connection to this
        # file, bot or dashboard, inherits it.
        #
        # CORRECTION (pass #2 review): busy_timeout, unlike
        # journal_mode, is NOT a persistent file-level setting — it's
        # per-connection. Setting it here only affects this one
        # connection, not the dozens of others opened elsewhere via
        # plain aiosqlite.connect(DB_PATH). This isn't a live bug only
        # because Python's sqlite3 (which aiosqlite wraps) already
        # defaults new connections to a 5-second busy timeout on its
        # own — so those other connections get equivalent behavior by
        # accident, not because of this pragma. Left in place since
        # it's harmless and self-documenting; just don't rely on this
        # line alone if that default ever changes.
        try:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA busy_timeout=5000")
        except Exception as e:
            print(f"[DB] Failed to set WAL mode / busy_timeout: {e}")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS mvp_scores (
                guild_id      INTEGER,
                user_id       INTEGER,
                date          TEXT,
                message_score REAL DEFAULT 0,
                voice_minutes REAL DEFAULT 0,
                total_score   REAL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id, date)
            )
        """)

        # CLEANUP (dark-fixes pass #2): voice_sessions dropped from
        # schema — confirmed zero read/write references anywhere in
        # cogs/ or dashboard/ (only comments referencing the old name
        # remain, e.g. cogs/mvp.py). Superseded entirely by the
        # tick-based activity engine (on_activity_voice_tick), which
        # doesn't need join/leave bookkeeping. Not DROPping the table
        # from any already-deployed DB file here (that's a manual,
        # explicit operator action) — this just stops a fresh DB from
        # ever creating it again.

        await db.execute("""
            CREATE TABLE IF NOT EXISTS activity_stats (
                guild_id          INTEGER,
                user_id           INTEGER,
                date              TEXT,
                messages_count    INTEGER DEFAULT 0,
                words_count       INTEGER DEFAULT 0,
                voice_minutes     REAL DEFAULT 0,
                forum_posts_count INTEGER DEFAULT 0,
                PRIMARY KEY (guild_id, user_id, date)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_activity_guild
            ON activity_stats(guild_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_activity_guild_date
            ON activity_stats(guild_id, date)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS levels (
                guild_id INTEGER,
                user_id  INTEGER,
                xp       INTEGER DEFAULT 0,
                level    INTEGER DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            )
        """)

        # Phase 5 / Prestige system: prestige tier lives on the same
        # per-member row as xp/level rather than a separate table —
        # it's a third dimension of the same "how far has this member
        # progressed" state, and every existing query that already
        # SELECTs from levels by (guild_id, user_id) only needs one
        # more column, not a join, to also know prestige tier.
        try:
            cursor = await db.execute("PRAGMA table_info(levels)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "prestige" not in cols:
                await add_column_if_missing(db, 'levels', 'prestige', 'INTEGER DEFAULT 0')
                await db.commit()
        except Exception as e:
            print(f"[MIGRATION] levels.prestige: {e}")
            raise

        await db.execute("""
            CREATE TABLE IF NOT EXISTS economy (
                guild_id INTEGER,
                user_id  INTEGER,
                balance  INTEGER DEFAULT 0,
                diamonds INTEGER DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        try:
            cursor = await db.execute("PRAGMA table_info(economy)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "diamonds" not in cols:
                await add_column_if_missing(db, 'economy', 'diamonds', 'INTEGER DEFAULT 0')
                await db.commit()
        except Exception as e:
            print(f"[MIGRATION] economy.diamonds: {e}")
            raise

        await db.execute("""
            CREATE TABLE IF NOT EXISTS warnings (
                guild_id               INTEGER,
                user_id                INTEGER,
                moderator_id           INTEGER,
                reason                 TEXT,
                timestamp              TEXT,
                user_display_name      TEXT DEFAULT 'Unknown User',
                user_avatar_url        TEXT,
                moderator_display_name TEXT DEFAULT 'Unknown Moderator'
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id      INTEGER,
                channel_id    INTEGER,
                user_id       INTEGER,
                staff_role_id INTEGER,
                status        TEXT DEFAULT 'open',
                category      TEXT,
                claimed_by    INTEGER,
                tags          TEXT,
                created_at    TEXT
            )
        """)

        try:
            cursor = await db.execute("PRAGMA table_info(tickets)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "staff_role_id" not in cols:
                await add_column_if_missing(db, 'tickets', 'staff_role_id', 'INTEGER')
                await db.commit()
        except Exception as e:
            print(f"[MIGRATION] tickets.staff_role_id: {e}")
            raise

        # CLEANUP (dark-fixes pass #2): ticket_config dropped from
        # schema — confirmed zero read/write references anywhere (only
        # comments remain, e.g. cogs/tickets.py's P1 #10 fix note).
        # /ticket_setup writes to ticket_settings now; this legacy
        # table was never populated by any current code path. See
        # voice_sessions cleanup note above for the same reasoning re:
        # not touching already-deployed DB files here.

        await db.execute("""
            CREATE TABLE IF NOT EXISTS embed_templates (
                guild_id INTEGER,
                name     TEXT,
                data     TEXT,
                PRIMARY KEY (guild_id, name)
            )
        """)

        await db.execute(REACTION_ROLES_CREATE_SQL.format(name="IF NOT EXISTS reaction_roles"))

        await db.execute("""
            CREATE TABLE IF NOT EXISTS reaction_role_panels (
                message_id           INTEGER PRIMARY KEY,
                guild_id             INTEGER,
                exclusive            INTEGER DEFAULT 0,
                max_roles            INTEGER DEFAULT 0,
                require_confirmation INTEGER DEFAULT 0
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS reaction_role_selects (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id             INTEGER NOT NULL,
                channel_id           INTEGER NOT NULL,
                message_id           INTEGER NOT NULL,
                row_index            INTEGER NOT NULL DEFAULT 0,
                custom_id            TEXT NOT NULL,
                placeholder          TEXT,
                min_values           INTEGER NOT NULL DEFAULT 1,
                max_values           INTEGER NOT NULL DEFAULT 1,
                disabled             INTEGER NOT NULL DEFAULT 0
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS reaction_role_select_options (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                select_id            INTEGER NOT NULL,
                message_id           INTEGER NOT NULL,
                role_id              INTEGER NOT NULL,
                label                TEXT NOT NULL,
                description          TEXT,
                emoji                TEXT,
                booster_only         INTEGER NOT NULL DEFAULT 0,
                required_role_id     INTEGER DEFAULT NULL,
                expiry_days          INTEGER NOT NULL DEFAULT 0,
                position             INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (select_id) REFERENCES reaction_role_selects(id) ON DELETE CASCADE
            )
        """)

        await db.execute("CREATE INDEX IF NOT EXISTS idx_rr_selects_msg ON reaction_role_selects(message_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_rr_selects_guild ON reaction_role_selects(guild_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_rr_select_opts_sel ON reaction_role_select_options(select_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_rr_select_opts_msg ON reaction_role_select_options(message_id, role_id)")
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_delete_reaction_role_select_options
            AFTER DELETE ON reaction_role_selects
            BEGIN
                DELETE FROM reaction_role_select_options WHERE select_id = OLD.id;
            END;
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS embed_send_nonces (
                nonce TEXT PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_embed_send_nonces_msg ON embed_send_nonces(message_id)")

        # PHASE 5 TAIL FIX: message_id added to the key here too,
        # matching database.py's central schema/migration — see
        # that file for the full explanation. This CREATE is a
        # no-op in practice (database.py's init_db() already runs
        # and migrates the table before any cog's on_ready fires),
        # kept only so this cog's own schema doesn't drift from
        # the canonical one if ensure_table() is ever called from
        # a context where init_db() hasn't run yet.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS reaction_role_expiry (
                guild_id   INTEGER,
                user_id    INTEGER,
                role_id    INTEGER,
                message_id INTEGER NOT NULL DEFAULT 0,
                expires_at TEXT,
                PRIMARY KEY (guild_id, user_id, role_id, message_id)
            )
        """)
        # Serialize the schema check and rebuild across startup processes.
        await db.commit()
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute("PRAGMA table_info(reaction_role_expiry)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "message_id" not in cols:
                # Preserve explicit indexes and triggers that would otherwise
                # be dropped along with the renamed legacy table. Autoindexes
                # are recreated by the new PRIMARY KEY, so have no SQL here.
                cursor = await db.execute(
                    "SELECT sql FROM sqlite_master WHERE tbl_name=? "
                    "AND type IN ('index', 'trigger') AND sql IS NOT NULL "
                    "ORDER BY type, name", ("reaction_role_expiry",))
                dependent_schema = [row[0] for row in await cursor.fetchall()]
                # Table predates message_id being part of the primary
                # key — SQLite can't ALTER a PK in place, so rebuild.
                # Legacy rows get message_id=0 (best we can do — the
                # panel they belonged to isn't recoverable from the
                # old schema); this only affects expiry rows written
                # before this fix shipped, and worst case is one
                # already-in-flight expiry falling back to "no known
                # panel" instead of being lost.
                # Build the replacement under a temporary name, then drop the
                # original and rename the replacement into place. Renaming the
                # LIVE table away first makes SQLite rewrite every view and
                # trigger on OTHER tables that mention it to the `_old` name,
                # which is then dropped, leaving them permanently dangling.
                # legacy_alter_table stops the rename from re-parsing (and
                # rejecting) those objects while the name is briefly absent.
                await db.execute("DROP TABLE IF EXISTS reaction_role_expiry_new")
                await db.execute("""
                    CREATE TABLE reaction_role_expiry_new (
                        guild_id   INTEGER,
                        user_id    INTEGER,
                        role_id    INTEGER,
                        message_id INTEGER NOT NULL DEFAULT 0,
                        expires_at TEXT,
                        PRIMARY KEY (guild_id, user_id, role_id, message_id)
                    )
                """)
                await db.execute("""
                    INSERT INTO reaction_role_expiry_new
                        (guild_id, user_id, role_id, message_id, expires_at)
                    SELECT guild_id, user_id, role_id, 0, expires_at
                    FROM reaction_role_expiry
                """)
                old_count = (await (await db.execute(
                    "SELECT COUNT(*) FROM reaction_role_expiry")).fetchone())[0]
                new_count = (await (await db.execute(
                    "SELECT COUNT(*) FROM reaction_role_expiry_new")).fetchone())[0]
                if old_count != new_count:
                    raise RuntimeError(
                        f"reaction_role_expiry rebuild would lose rows "
                        f"({old_count} -> {new_count}); aborted")
                await db.execute("DROP TABLE reaction_role_expiry")
                await db.execute("PRAGMA legacy_alter_table=ON")
                try:
                    await db.execute(
                        "ALTER TABLE reaction_role_expiry_new "
                        "RENAME TO reaction_role_expiry")
                finally:
                    await db.execute("PRAGMA legacy_alter_table=OFF")
                for statement in dependent_schema:
                    await db.execute(statement)
                await db.commit()
                print("[MIGRATION] reaction_role_expiry rebuilt with "
                      "message_id in primary key")
            else:
                await db.commit()
        except Exception:
            await db.rollback()
            raise

        await db.execute("""
            CREATE TABLE IF NOT EXISTS rr_panels (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id             INTEGER,
                title                TEXT,
                description          TEXT,
                color                TEXT,
                channel_id           TEXT,
                buttons              TEXT,
                exclusive            INTEGER DEFAULT 0,
                max_roles            INTEGER DEFAULT 0,
                require_confirmation INTEGER DEFAULT 0,
                required_role        TEXT
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS custom_commands (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id          INTEGER,
                trigger           TEXT,
                allowed_roles     TEXT DEFAULT '[]',
                actions           TEXT DEFAULT '[]',
                embed_title       TEXT,
                embed_description TEXT,
                embed_color       TEXT DEFAULT '#ED4245',
                log_channel_id    INTEGER,
                same_channel      INTEGER DEFAULT 0,
                dm_member         INTEGER DEFAULT 0,
                dm_message        TEXT,
                requires_mention  INTEGER DEFAULT 1,
                requires_reason   INTEGER DEFAULT 0,
                enabled           INTEGER DEFAULT 1,
                created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS triggers (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id          INTEGER,
                trigger_words     TEXT,
                response_text     TEXT,
                response_embed    TEXT,
                response_type     TEXT DEFAULT 'text',
                match_type        TEXT DEFAULT 'contains',
                fuzzy_match       INTEGER DEFAULT 0,
                fuzzy_threshold   INTEGER DEFAULT 80,
                case_sensitive    INTEGER DEFAULT 0,
                response_chance   INTEGER DEFAULT 100,
                cooldown_seconds  INTEGER DEFAULT 0,
                allowed_channels  TEXT,
                enabled           INTEGER DEFAULT 1
            )
        """)

        try:
            cursor = await db.execute("PRAGMA table_info(triggers)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "fuzzy_threshold" not in cols:
                await add_column_if_missing(db, 'triggers', 'fuzzy_threshold', 'INTEGER DEFAULT 80')
            if "cooldown_seconds" not in cols:
                await add_column_if_missing(db, 'triggers', 'cooldown_seconds', 'INTEGER DEFAULT 0')
            await db.commit()
        except Exception as e:
            print(f"[MIGRATION] triggers.fuzzy_threshold/cooldown_seconds: {e}")
            raise

        await db.execute("""
            CREATE TABLE IF NOT EXISTS bot_settings (
                key   TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        # CLEANUP (dark-fixes pass #2): disabled_commands dropped from
        # schema — confirmed zero references anywhere. Superseded by
        # command_toggles (see main.py, dashboard/app.py's
        # config_commands route), which is the table actually in use.

        await db.execute("""
            CREATE TABLE IF NOT EXISTS mod_logs (
                id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id               INTEGER,
                action                 TEXT,
                moderator_id           INTEGER,
                target_id              INTEGER,
                reason                 TEXT,
                timestamp              TEXT,
                user_display_name      TEXT DEFAULT 'Unknown User',
                user_avatar_url        TEXT,
                moderator_display_name TEXT DEFAULT 'Unknown Moderator',
                source                 TEXT DEFAULT 'bot',
                extra_actions          TEXT,
                duration_minutes       INTEGER,
                evidence_url           TEXT,
                deleted                INTEGER DEFAULT 0,
                deleted_by             INTEGER,
                deleted_at             TEXT
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS moderation_logs (
                id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id               INTEGER NOT NULL,
                user_id                INTEGER NOT NULL,
                user_display_name      TEXT NOT NULL,
                user_avatar_url        TEXT,
                moderator_id           INTEGER NOT NULL,
                moderator_display_name TEXT NOT NULL,
                action                 TEXT NOT NULL,
                reason                 TEXT,
                source                 TEXT NOT NULL,
                extra_actions          TEXT,
                duration_minutes       INTEGER,
                evidence_url           TEXT,
                expires_at             TIMESTAMP,
                deleted                INTEGER DEFAULT 0,
                deleted_by             INTEGER,
                deleted_at             TIMESTAMP,
                created_at             TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ml_guild
            ON moderation_logs(guild_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ml_user
            ON moderation_logs(user_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ml_date
            ON moderation_logs(created_at)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS warning_thresholds (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id         INTEGER NOT NULL,
                warn_count       INTEGER NOT NULL,
                action           TEXT NOT NULL,
                duration_minutes INTEGER,
                role_id          INTEGER,
                enabled          INTEGER DEFAULT 1,
                created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_wt_guild
            ON warning_thresholds(guild_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id                 INTEGER PRIMARY KEY,
                prefix                   TEXT DEFAULT '/',
                timezone                 TEXT DEFAULT 'Africa/Cairo',
                language                 TEXT DEFAULT 'en',
                log_channel_id           INTEGER,
                -- Currency DISPLAY config (name + emoji per currency).
                -- Deliberately NULL by default: utils/currency.py is the
                -- one place that decides what a blank value resolves to,
                -- so the defaults live there and nowhere else. See that
                -- module's header — these columns are owned by the
                -- Economy page, and no other file may read or write them.
                currency_name            TEXT,
                coin_emoji_id            TEXT,
                diamond_name             TEXT,
                diamond_emoji_id         TEXT,
                status_rotation_enabled  INTEGER DEFAULT 0,
                status_rotation_interval INTEGER DEFAULT 5,
                updated_at               TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_gs_guild
            ON guild_settings(guild_id)
        """)

        try:
            cursor = await db.execute("PRAGMA table_info(guild_settings)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "diamond_exchange_rate" not in cols:
                await add_column_if_missing(db, 'guild_settings', 'diamond_exchange_rate', 'INTEGER DEFAULT 500')
            # Wallet pass (Streak/Inventory phase): currency display
            # metadata is fully configurable (names + emoji icons), so
            # no coin/diamond label or emoji is hardcoded in the UI.
            # `currency_emoji_id` was the pre-Wallet primary-currency icon
            # column; it was superseded by `coin_emoji_id`. These four
            # columns are read and written ONLY through utils/currency.py —
            # see that module's header for why currency display config
            # lives here but is owned by the Economy page.
            # These ALTERs deliberately add the columns with NO DEFAULT.
            # "Unset" must be NULL, not a copy of the default string:
            # utils/currency.py is the single source of truth for what a
            # blank value resolves to (its DEFAULT_* constants), and it
            # already treats NULL/'' as unset. Baking 'Coins'/'🪙' into a
            # column default would (a) put the defaults in a second place
            # that can drift from the resolver, and (b) make "never
            # configured" indistinguishable from "configured to the
            # default" — which is exactly what the carry-over below needs
            # to tell apart. `currency_name` is added here too so an older
            # database missing that column self-heals the same way the
            # other three already did.
            added_coin_emoji = "coin_emoji_id" not in cols
            if "currency_name" not in cols:
                await add_column_if_missing(db, 'guild_settings', 'currency_name', 'TEXT')
            if added_coin_emoji:
                added_coin_emoji = await add_column_if_missing(db, 'guild_settings', 'coin_emoji_id', 'TEXT')
            if "diamond_name" not in cols:
                await add_column_if_missing(db, 'guild_settings', 'diamond_name', 'TEXT')
            if "diamond_emoji_id" not in cols:
                await add_column_if_missing(db, 'guild_settings', 'diamond_emoji_id', 'TEXT')
            await db.commit()

            # One-time carry-over for guilds that configured a primary
            # currency icon BEFORE the column split. On those databases
            # `currency_emoji_id` holds the only icon the owner ever set,
            # and the freshly-added `coin_emoji_id` is NULL for every
            # existing row. Copy the value across so the admin's icon
            # survives instead of silently reverting to the default.
            #
            # The copy is gated on `added_coin_emoji`, so it runs only on
            # the one init_db() that actually creates the column — it can
            # never re-fire later and overwrite an icon an admin set
            # deliberately through the Economy page (including deliberately
            # choosing the default). The NULL-only WHERE is a second
            # belt-and-braces guard for the same thing.
            #
            # The legacy column is deliberately NOT dropped — this
            # project's established rule is never to DROP a column on an
            # already-deployed SQLite file (see the ticket_config /
            # voice_sessions cleanup notes earlier in this file).
            if added_coin_emoji and "currency_emoji_id" in cols:
                cursor = await db.execute("""
                    UPDATE guild_settings
                       SET coin_emoji_id = currency_emoji_id
                     WHERE currency_emoji_id IS NOT NULL
                       AND trim(currency_emoji_id) <> ''
                       AND (coin_emoji_id IS NULL
                            OR trim(coin_emoji_id) = '')
                """)
                await db.commit()
                if cursor.rowcount:
                    print(f"[MIGRATION] carried over legacy currency icon "
                          f"for {cursor.rowcount} guild(s) "
                          f"(currency_emoji_id -> coin_emoji_id)")
        except Exception as e:
            print(f"[MIGRATION] guild_settings currency columns: {e}")
            raise

        # Cairo canonical: normalize legacy UTC / Asia/Cairo to Africa/Cairo
        try:
            await db.execute("UPDATE guild_settings SET timezone='Africa/Cairo' WHERE timezone IN ('UTC','Etc/UTC','Asia/Cairo')")
            await db.execute("UPDATE guild_settings SET timezone='Africa/Cairo' WHERE timezone IS NULL OR trim(timezone)=''")
            await db.commit()
        except Exception as e:
            print(f"[MIGRATION] timezone normalization: {e}")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS guild_settings_kv (
                guild_id   INTEGER NOT NULL,
                key        TEXT NOT NULL,
                value      TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, key)
            )
        """)

        # Per-server bot profile: nickname, avatar, banner, and bio are
        # ALL genuinely per-guild via Discord's "Modify Current Member"
        # endpoint (PATCH /guilds/{id}/members/@me — see
        # utils/bot_profile.py's header for the confirmed field list).
        # Nothing here is cosmetic-only; this is what Discord's own
        # client shows for the bot in THIS server, and nowhere else.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS guild_bot_profile (
                guild_id   INTEGER PRIMARY KEY,
                nickname   TEXT,
                avatar_url TEXT,
                banner_url TEXT,
                bio        TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        try:
            cursor = await db.execute("PRAGMA table_info(guild_bot_profile)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "banner_url" not in cols:
                await add_column_if_missing(db, 'guild_bot_profile', 'banner_url', 'TEXT')
            if "bio" not in cols:
                await add_column_if_missing(db, 'guild_bot_profile', 'bio', 'TEXT')
            await db.commit()
        except Exception as e:
            print(f"[MIGRATION] guild_bot_profile.banner_url/bio: {e}")
            raise

        await db.execute("""
            CREATE TABLE IF NOT EXISTS status_messages (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                text     TEXT NOT NULL,
                type     TEXT DEFAULT 'playing',
                position INTEGER DEFAULT 0,
                enabled  INTEGER DEFAULT 1
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS welcome_config (
                guild_id          INTEGER PRIMARY KEY,
                join_enabled      INTEGER DEFAULT 0,
                join_channel_id   INTEGER,
                auto_role_id      INTEGER,
                join_message_mode TEXT DEFAULT 'random',
                leave_enabled     INTEGER DEFAULT 0,
                leave_channel_id  INTEGER,
                rules_enabled     INTEGER DEFAULT 0,
                rules_channel_id  INTEGER,
                rules_role_id     INTEGER,
                rules_button_text TEXT DEFAULT '✅ I Accept',
                updated_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS welcome_messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                type       TEXT NOT NULL,
                embed_data TEXT NOT NULL,
                position   INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_wm_guild
            ON welcome_messages(guild_id)
        """)

        # Run the Leveling config schema/data migration transactionally. The
        # helper is idempotent for schema work and marker-gated for baseline
        # updates, so startup never re-applies defaults over Dashboard choices.
        await db.commit()
        await migrate_leveling_config(db)

        # Persistent one-hour anti-spam budget. Each incident deduction is
        # recorded atomically with levels.xp by apply_spam_penalty(), so an
        # in-memory/cog restart cannot reset the cumulative limit.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_spam_penalty_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id    INTEGER NOT NULL,
                user_id     INTEGER NOT NULL,
                created_at  REAL NOT NULL,
                deducted    INTEGER NOT NULL CHECK (deducted > 0),
                rolling_cap INTEGER NOT NULL CHECK (rolling_cap >= 0)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_leveling_spam_penalties_member_time
            ON leveling_spam_penalty_events(guild_id, user_id, created_at)
        """)

        # Persist the active spam episode separately from the in-memory
        # detector's short-lived message history. One row per member retains
        # the current incident, its quiet-window deadline, the one-time
        # penalty/warning claims, and the last-warning time across restarts.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_spam_incidents (
                guild_id          INTEGER NOT NULL,
                user_id           INTEGER NOT NULL,
                incident_id       TEXT NOT NULL,
                active_until      REAL NOT NULL,
                penalty_attempted INTEGER NOT NULL DEFAULT 0,
                warning_attempted INTEGER NOT NULL DEFAULT 0,
                last_warning_at   REAL,
                PRIMARY KEY (guild_id, user_id)
            )
        """)

        # Existing penalty ledgers predate incident ids. SQLite cannot add
        # this column conditionally in CREATE TABLE, so migrate it in place;
        # legacy budget rows remain valid with a NULL incident_id.
        cursor = await db.execute(
            "PRAGMA table_info(leveling_spam_penalty_events)")
        penalty_columns = {row[1] for row in await cursor.fetchall()}
        if "incident_id" not in penalty_columns:
            await add_column_if_missing(db, 'leveling_spam_penalty_events', 'incident_id', 'TEXT')
        await db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
                idx_leveling_spam_penalties_incident
            ON leveling_spam_penalty_events(guild_id, user_id, incident_id)
            WHERE incident_id IS NOT NULL
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_rewards (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                level      INTEGER NOT NULL,
                role_id    INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_lr_guild
            ON leveling_rewards(guild_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_currency_rewards (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                level      INTEGER NOT NULL,
                currency   TEXT NOT NULL DEFAULT 'balance',
                amount     INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_lcr_guild
            ON leveling_currency_rewards(guild_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_shop_rewards (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                level      INTEGER NOT NULL,
                item_id    INTEGER NOT NULL,
                quantity   INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(guild_id, level, item_id)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_lsr_guild
            ON leveling_shop_rewards(guild_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_boost_rewards (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id       INTEGER NOT NULL,
                level          INTEGER NOT NULL,
                multiplier     REAL NOT NULL,
                duration_hours INTEGER NOT NULL,
                created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (guild_id, level)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_leveling_boost_rewards_guild
            ON leveling_boost_rewards(guild_id)
        """)

        # Booster-only level rewards: 'everyone' (default, every existing row)
        # or 'boosters'. Idempotent in-place migration; XP-boost rewards are
        # deliberately not included.
        for _reward_table in ("leveling_rewards", "leveling_currency_rewards",
                              "leveling_shop_rewards"):
            cursor = await db.execute(f"PRAGMA table_info({_reward_table})")
            _reward_columns = {row[1] for row in await cursor.fetchall()}
            if "audience" not in _reward_columns:
                await add_column_if_missing(db, _reward_table, 'audience', "TEXT NOT NULL DEFAULT 'everyone'")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_reset_config (
                guild_id   INTEGER PRIMARY KEY,
                enabled    INTEGER DEFAULT 0,
                period     TEXT DEFAULT 'weekly',
                last_reset TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_leaderboard_history (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id     INTEGER NOT NULL,
                user_id      INTEGER NOT NULL,
                xp           INTEGER NOT NULL,
                level        INTEGER NOT NULL,
                rank         INTEGER NOT NULL,
                period       TEXT NOT NULL,
                period_end   TIMESTAMP NOT NULL,
                created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_llh_guild
            ON leveling_leaderboard_history(guild_id, period_end)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_active_boosts (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                multiplier REAL NOT NULL,
                expires_at TIMESTAMP NOT NULL,
                source     TEXT DEFAULT 'shop',
                origin_op_id TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_lab_guild_user
            ON leveling_active_boosts(guild_id, user_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_lab_expires
            ON leveling_active_boosts(expires_at)
        """)
        # Shop purchases: a boost's `id` is only unique per row, not per
        # purchase — one member can hold several boosts at once, so a
        # compensation descriptor carrying a `boost_id` cannot prove the row
        # belongs to THIS operation from the row id alone. `origin_op_id`
        # records the purchase operation that created the boost (NULL for
        # every non-Shop producer and for rows written before this column
        # existed, which the rollback treats as unprovable and never deletes).
        # `source` keeps its existing meaning and is not reused for this.
        # Additive and idempotent, the same pattern as
        # `equipped_roles.entry_key` above.
        cursor = await db.execute("PRAGMA table_info(leveling_active_boosts)")
        if "origin_op_id" not in {c[1] for c in await cursor.fetchall()}:
            # This column is required, not optional: every shop boost INSERT
            # names it, and the late-delivery rollback uses it to prove which
            # purchase created a boost. Logging the failure and continuing (as
            # this used to) starts the bot against a schema where every boost
            # grant raises `no such column: origin_op_id` — a silent, delayed
            # outage that looks like a grant bug. Refuse to start instead, and
            # name the fix.
            try:
                await add_column_if_missing(db, 'leveling_active_boosts', 'origin_op_id', 'TEXT')
            except Exception as exc:
                print("=" * 60)
                print("FATAL: could not add leveling_active_boosts.origin_op_id")
                print(f"  {exc}")
                print("  -> Shop XP boosts cannot be granted or rolled back")
                print("     without this column, so startup is aborted rather")
                print("     than continuing into an inconsistent schema.")
                print("  -> Check database write permissions / disk space, then")
                print("     restart. Existing rows keep working once the ALTER")
                print("     succeeds (it is additive and idempotent).")
                print("=" * 60)
                raise

        # Level-claim boosts only. Shop and potion rows use other source
        # values, so this index does not limit those inserts.
        await db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_lab_level_claim_source
            ON leveling_active_boosts(source)
            WHERE source LIKE 'level_claim:%'
        """)

        # Daily / Streak (persisted): replaces the old in-memory
        # _daily_cooldowns dict in cogs/economy.py, which did not
        # survive a bot restart and had no concept of a streak at
        # all. last_claim_date is stored as a Cairo calendar date
        # string ('YYYY-MM-DD', Africa/Cairo) rather than a timestamp
        # specifically so "same day / previous day / missed a day" is a
        # plain string comparison in utils/daily_engine.py, with zero
        # timezone ambiguity. Storage is Cairo date, not UTC. One row per (guild_id, user_id); the
        # claim-check-and-write against this table runs inside a
        # single BEGIN IMMEDIATE transaction (see daily_engine.py) so
        # a double-click or two concurrent /daily invocations can't
        # both succeed.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS daily_claims (
                guild_id        INTEGER NOT NULL,
                user_id         INTEGER NOT NULL,
                last_claim_date TEXT NOT NULL,
                streak_count    INTEGER NOT NULL DEFAULT 1,
                last_claimed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_daily_claims_last_date
            ON daily_claims(last_claim_date)
        """)
        # Durable DM-only break-notification outbox. The prior claim date is
        # the episode key, so the scheduler and a claim racing it can enqueue
        # only one notice for the same broken streak.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS streak_break_notifications (
                guild_id          INTEGER NOT NULL,
                user_id           INTEGER NOT NULL,
                break_after_date  TEXT NOT NULL,
                streak_count      INTEGER NOT NULL,
                status            TEXT NOT NULL DEFAULT 'pending',
                attempts          INTEGER NOT NULL DEFAULT 0,
                next_attempt_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_attempt_at   TIMESTAMP,
                sent_at           TIMESTAMP,
                last_error        TEXT,
                created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id, break_after_date)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_streak_break_notifications_due
            ON streak_break_notifications(status, next_attempt_at)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_bonus_roles (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                role_id    INTEGER NOT NULL,
                multiplier REAL DEFAULT 1.5,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_lbr_guild
            ON leveling_bonus_roles(guild_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_blacklist_roles (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                role_id    INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Phase D3 / Member Blacklist system.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_member_blacklist (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                reason     TEXT DEFAULT '',
                created_by INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(guild_id, user_id)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_lmb_guild_user
            ON leveling_member_blacklist(guild_id, user_id)
        """)

        # The dashboard process has no Discord cache, so it cannot give roles back
        # after an unblacklist. It queues the member here and the bot's sweep
        # (utils.level_claims.process_blacklist_roles) restores them.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS leveling_blacklist_restores (
                guild_id  INTEGER NOT NULL,
                user_id   INTEGER NOT NULL,
                queued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id)
            )
        """)

        # Phase 5 / Prestige system. One config row per guild
        # (min_level gate + on/off), plus one row per (guild, tier)
        # mapping a prestige tier number to the Discord role granted
        # for reaching it. Mirrors leveling_rewards' shape (a small
        # per-guild CRUD table of level/tier -> role_id) rather than
        # inventing a new pattern.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS prestige_config (
                guild_id   INTEGER PRIMARY KEY,
                enabled    INTEGER DEFAULT 1,
                min_level  INTEGER DEFAULT 50,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS prestige_roles (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                tier       INTEGER NOT NULL,
                role_id    INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(guild_id, tier)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_pr_guild
            ON prestige_roles(guild_id)
        """)

        # The finalized Prestige system (replaces the old XP/level-gated
        # reset mechanic): the per-tier currency multipliers live here.
        # One row per (guild, tier 1..6). Rows are seeded lazily to the
        # locked defaults on first read (see utils/prestige.py), so a
        # fresh install gets a complete, valid config without an admin
        # having to touch the dashboard first. Purely additive; existing
        # games/servers are unaffected.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS prestige_tiers (
                guild_id           INTEGER NOT NULL,
                tier               INTEGER NOT NULL,
                coins_multiplier   REAL DEFAULT 1.0,
                diamonds_multiplier REAL DEFAULT 1.0,
                PRIMARY KEY (guild_id, tier)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_pt_guild
            ON prestige_tiers(guild_id)
        """)

        # Booster-only Prestige VI shop activation. Permanent prestige
        # stays I-V on levels.prestige; this table only records that the
        # member activated the VI shop entry. Effective VI additionally
        # requires an active boost at read time (utils/prestige.py).
        await db.execute("""
            CREATE TABLE IF NOT EXISTS prestige_vi_activations (
                guild_id   INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                activated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id)
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS mvp_config (
                guild_id            INTEGER PRIMARY KEY,
                mvp_role_id         INTEGER,
                announce_channel_id INTEGER,
                reset_hours         INTEGER DEFAULT 24,
                enabled             INTEGER DEFAULT 1,
                cycle_hours         INTEGER DEFAULT 6,
                chat_word_weight    REAL DEFAULT 1.0,
                voice_minute_weight REAL DEFAULT 2.0,
                daily_reset_hour    INTEGER DEFAULT 0
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS mvp_history (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id          INTEGER NOT NULL,
                user_id           INTEGER NOT NULL,
                user_display_name TEXT NOT NULL,
                cycle_start       TIMESTAMP NOT NULL,
                cycle_end         TIMESTAMP NOT NULL,
                score             INTEGER NOT NULL,
                created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_mvph_guild
            ON mvp_history(guild_id)
        """)

        # MVP v2 (additive only): per-guild ranks/rewards/threshold, a
        # per-cycle score table (mvp_scores is untouched), the open-cycle
        # pointer, and the payout ledger that makes payouts idempotent.
        await add_column_if_missing(db, 'mvp_config', 'winner_ranks', 'INTEGER NOT NULL DEFAULT 1')
        await add_column_if_missing(db, 'mvp_config', 'rank_rewards', "TEXT NOT NULL DEFAULT '[]'")
        await add_column_if_missing(db, 'mvp_config', 'min_activity_words', 'REAL NOT NULL DEFAULT 0')
        await add_column_if_missing(db, 'mvp_history', 'rank', 'INTEGER')
        await db.execute("""
            CREATE TABLE IF NOT EXISTS mvp_cycle_state (
                guild_id    INTEGER PRIMARY KEY,
                cycle_start TEXT NOT NULL,
                cycle_hours INTEGER NOT NULL
            )
        """)
        # History has rows for winners only. NULL means no verified checkpoint
        # yet; do not infer that the latest cycle had winners during migration.
        await add_column_if_missing(db, 'mvp_cycle_state', 'last_settled_end', 'TEXT')
        # A name alone is not proof that an interrupted/manual migration
        # supplied a nullable checkpoint. Never synthesize an award boundary.
        checkpoint = next(r for r in await (await db.execute(
            'PRAGMA table_info(mvp_cycle_state)')).fetchall() if r[1] == 'last_settled_end')
        if checkpoint[2].upper() != 'TEXT' or checkpoint[3] or checkpoint[4] not in (None, 'NULL'):
            raise sqlite3.OperationalError('incompatible mvp_cycle_state.last_settled_end')
        await db.execute("""
            CREATE TABLE IF NOT EXISTS mvp_cycle_scores (
                guild_id         INTEGER NOT NULL,
                cycle_start      TEXT NOT NULL,
                user_id          INTEGER NOT NULL,
                message_score    REAL NOT NULL DEFAULT 0,
                voice_minutes    REAL NOT NULL DEFAULT 0,
                total_score      REAL NOT NULL DEFAULT 0,
                last_activity_at TEXT,
                PRIMARY KEY (guild_id, cycle_start, user_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS mvp_payouts (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id       INTEGER NOT NULL,
                cycle_end      TEXT NOT NULL,
                rank           INTEGER NOT NULL,
                user_id        INTEGER NOT NULL,
                coins_base     INTEGER NOT NULL DEFAULT 0,
                coins_credited INTEGER NOT NULL DEFAULT 0,
                created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (guild_id, cycle_end, rank, user_id)
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS boost_config (
                guild_id               INTEGER PRIMARY KEY,
                enabled                INTEGER DEFAULT 1,
                boost1_role_id         INTEGER,
                boost2_role_id         INTEGER,
                boost2_channel_id      INTEGER,
                color_roles_enabled    INTEGER DEFAULT 0,
                auto_remove_on_unboost INTEGER DEFAULT 1
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS boost_color_roles (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id             INTEGER NOT NULL,
                role_id              INTEGER NOT NULL,
                role_name            TEXT NOT NULL,
                requires_boost_level INTEGER DEFAULT 2,
                created_at           TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS member_boost_events (
                guild_id              INTEGER NOT NULL,
                user_id               INTEGER NOT NULL,
                message_id            INTEGER NOT NULL,
                boost_delta           INTEGER NOT NULL,
                session_premium_since TEXT NOT NULL,
                created_at            TEXT NOT NULL,
                UNIQUE (guild_id, message_id)
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS member_boost_scan_state (
                guild_id                INTEGER PRIMARY KEY,
                channel_id              INTEGER,
                last_scanned_message_id INTEGER,
                status                  TEXT NOT NULL DEFAULT 'idle',
                updated_at              TEXT NOT NULL
            )
        """)

        # Delivery, not eligibility: a positive ledger event is not permission
        # to restore a role removed during the same continuous boost session.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS member_boost_role_state (
                guild_id              INTEGER NOT NULL,
                user_id               INTEGER NOT NULL,
                role_id               INTEGER NOT NULL,
                session_premium_since TEXT NOT NULL,
                status                TEXT NOT NULL CHECK(status IN
                    ('unverified','waiting','pending','in_flight','delivered',
                     'suppressed','removing','retired')),
                updated_at            TEXT NOT NULL,
                PRIMARY KEY (guild_id, user_id, role_id, session_premium_since)
            )
        """)

        # IF NOT EXISTS also succeeds for a truncated table. Do not run
        # delivery without its session key or destroy existing evidence.
        columns = await (await db.execute('PRAGMA table_info(member_boost_role_state)')).fetchall()
        shape = {r[1]: (r[2].upper(), r[3], r[5]) for r in columns}
        required = {
            'guild_id': ('INTEGER', 1, 1), 'user_id': ('INTEGER', 1, 2),
            'role_id': ('INTEGER', 1, 3), 'session_premium_since': ('TEXT', 1, 4),
            'status': ('TEXT', 1, 0), 'updated_at': ('TEXT', 1, 0),
        }
        # A longer key would allow two claims for the same role/session
        # and does not support the delivery worker's four-column UPSERT.
        if not required.items() <= shape.items() or any(r[5] > 4 for r in columns):
            raise sqlite3.OperationalError('incompatible member_boost_role_state columns or primary key')

        await db.execute("""
            CREATE TABLE IF NOT EXISTS shop_items (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id         INTEGER NOT NULL,
                name             TEXT NOT NULL,
                description      TEXT,
                price            INTEGER NOT NULL,
                type             TEXT NOT NULL,
                role_id          INTEGER,
                duration_hours   INTEGER,
                show_button      INTEGER DEFAULT 1,
                limited          INTEGER DEFAULT 0,
                limited_until    TIMESTAMP,
                max_stock        INTEGER,
                current_stock    INTEGER,
                featured         INTEGER DEFAULT 0,
                required_level   INTEGER DEFAULT 0,
                required_role_id INTEGER,
                enabled          INTEGER DEFAULT 1,
                created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_si_guild
            ON shop_items(guild_id)
        """)

        try:
            cursor = await db.execute("PRAGMA table_info(shop_items)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "price_diamonds" not in cols:
                await add_column_if_missing(db, 'shop_items', 'price_diamonds', 'INTEGER DEFAULT NULL')
                await db.commit()
        except Exception as e:
            print(f"[MIGRATION] shop_items.price_diamonds: {e}")
            raise

        try:
            cursor = await db.execute("PRAGMA table_info(shop_items)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "xp_boost_multiplier" not in cols:
                await add_column_if_missing(db, 'shop_items', 'xp_boost_multiplier', 'REAL DEFAULT NULL')
                await db.commit()
        except Exception as e:
            print(f"[MIGRATION] shop_items.xp_boost_multiplier: {e}")
            raise

        # Finalized Prestige system: shop items of type='prestige' carry
        # the permanent tier (1..5) they grant. NULL for every other item
        # type, so existing shop items are unchanged. Prestige is NOT an
        # inventory item and is never delivered via the reward engine.
        try:
            cursor = await db.execute("PRAGMA table_info(shop_items)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "prestige_tier" not in cols:
                await add_column_if_missing(db, 'shop_items', 'prestige_tier', 'INTEGER DEFAULT NULL')
                await db.commit()
        except Exception as e:
            print(f"[MIGRATION] shop_items.prestige_tier: {e}")
            raise

        # Rank Card foundation (item catalog / rarity / equip system,
        # pass 1 — schema + backend). shop_items gets two new,
        # optional admin-set fields: icon_url (shown on the future
        # /rank card's item grid + equipped-role slot) and rarity
        # (Common/Rare/Epic/Legendary/Mythical/Secret — the PRIMARY
        # sort key for that grid, locked with Dark; price is only a
        # tiebreaker within the same rarity, since minigame/event/
        # mission drops are often "free" and rarity is the only
        # signal that makes those sort sensibly against purchased
        # items). Both nullable/defaulted so every existing shop item
        # keeps working unchanged (rarity='common', icon_url=NULL —
        # renders with no icon, sorts at the bottom of its price
        # bracket, same as before this migration ran).
        try:
            cursor = await db.execute("PRAGMA table_info(shop_items)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "icon_url" not in cols:
                await add_column_if_missing(db, 'shop_items', 'icon_url', 'TEXT')
            if "rarity" not in cols:
                await add_column_if_missing(db, 'shop_items', 'rarity', "TEXT DEFAULT 'common'")
            await db.commit()
        except Exception as e:
            print(f"[MIGRATION] shop_items.icon_url/rarity: {e}")
            raise

        # Shop Publisher Step 1 (Slice 1): flat, guild-scoped presentation
        # categories. shop_categories holds NO commerce data (no price/
        # stock/duration/type) and shop_items.category_id is the ONLY link
        # between a product and its category — membership is presentation
        # metadata and NEVER implies publication. Nullable and never a
        # foreign key (this schema has none); deleting a category NULLs the
        # links (dashboard/api/shop_categories.py). V1 is flat: one category
        # per product, no hierarchy, no multi-category.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS shop_categories (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id          INTEGER NOT NULL,
                name              TEXT NOT NULL,
                emoji             TEXT DEFAULT '🎫',
                enabled           INTEGER DEFAULT 1,
                sort_order        INTEGER DEFAULT 0,
                created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_sc_guild
            ON shop_categories(guild_id)
        """)

        # Design Draft Persistence: saved Shop Designer drafts. Orchestration/
        # presentation configuration ONLY — never commerce truth (shop_items
        # stays the source), never category data, never resolved output or
        # publication state. design_json holds the Step 0 Design draft
        # {presentation, products, action}; its presentation is the design's
        # own snapshot (normalized at save) and source_template_name is
        # provenance only — never dereferenced after save. Hard-delete MVP;
        # no revisions or version history.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS shop_designs (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id             INTEGER NOT NULL,
                name                 TEXT NOT NULL,
                source_template_name TEXT,
                design_json          TEXT NOT NULL,
                created_at           TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at           TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_sd_guild
            ON shop_designs(guild_id)
        """)

        # Explicit Shop product-emoji preparation. Assets are application-wide
        # and keyed by final uploaded bytes; aliases remain guild/URL scoped.
        # Schema is centralized here, never created lazily by preview readers.
        from utils.shop_emoji import ensure_shop_emoji_schema
        await ensure_shop_emoji_schema(db)

        # Timed ownership + the Shop purchase journal. Additive by design:
        # `inventory_items` keeps its UNIQUE(guild, user, item_name) contract
        # (trade, reward provenance and reversal all rely on it), so temporary
        # holdings live beside it rather than re-keying it.
        from utils.timed_ownership import (
            ensure_timed_ownership_schema, ensure_purchase_journal_schema,
        )
        await ensure_timed_ownership_schema(db)
        await ensure_purchase_journal_schema(db)

        # Role Replacement (dashboard-managed keep/conflict role pairs). Purely
        # additive: three new tables, no existing table or row is touched.
        from utils.role_replacement import ensure_role_replacement_schema
        await ensure_role_replacement_schema(db)

        # Publication identity/state only. The live message is always rebuilt
        # from shop_designs + current shop_items; never persist commerce or
        # rendered payload snapshots here. No Design/channel uniqueness:
        # each explicit Publish creates a separate association.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS shop_publications (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id            INTEGER NOT NULL,
                design_id           INTEGER NOT NULL,
                channel_id          INTEGER NOT NULL,
                message_id          INTEGER,
                status              TEXT NOT NULL DEFAULT 'pending',
                last_error          TEXT,
                created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_published_at   TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_sp_guild_design
            ON shop_publications(guild_id, design_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_sp_guild_channel
            ON shop_publications(guild_id, channel_id)
        """)

        try:
            cursor = await db.execute("PRAGMA table_info(shop_items)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "category_id" not in cols:
                await add_column_if_missing(db, 'shop_items', 'category_id', 'INTEGER')
                await db.commit()
        except Exception as e:
            print(f"[MIGRATION] shop_items.category_id: {e}")
            raise

        # Shop Designer Step 1: explicit one-level product family. Existing
        # rows remain roots (NULL); names are never used to infer options.
        # Triggers enforce the relationship because SQLite foreign-key
        # enforcement is connection-local and existing callers do not all
        # enable PRAGMA foreign_keys.
        cursor = await db.execute("PRAGMA table_info(shop_items)")
        cols = [c[1] for c in await cursor.fetchall()]
        if "option_of_id" not in cols:
            await add_column_if_missing(db, 'shop_items', 'option_of_id', 'INTEGER DEFAULT NULL')
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_si_guild_option
            ON shop_items(guild_id, option_of_id)
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS shop_item_option_insert_guard
            BEFORE INSERT ON shop_items
            WHEN NEW.option_of_id IS NOT NULL
            BEGIN
                SELECT CASE WHEN NOT EXISTS (
                    SELECT 1 FROM shop_items p
                    WHERE p.id = NEW.option_of_id
                      AND p.guild_id = NEW.guild_id
                      AND p.option_of_id IS NULL
                ) THEN RAISE(ABORT, 'option parent must be a same-guild root') END;
            END
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS shop_item_option_update_guard
            BEFORE UPDATE OF id, option_of_id, guild_id ON shop_items
            BEGIN
                SELECT CASE WHEN NEW.option_of_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM shop_items p
                    WHERE p.id = NEW.option_of_id
                      AND p.id != NEW.id
                      AND p.guild_id = NEW.guild_id
                      AND p.option_of_id IS NULL
                ) THEN RAISE(ABORT, 'option parent must be a different same-guild root') END;
                SELECT CASE WHEN NEW.option_of_id IS NOT NULL AND EXISTS (
                    SELECT 1 FROM shop_items child
                    WHERE child.option_of_id = OLD.id
                ) THEN RAISE(ABORT, 'a product with options cannot become an option') END;
                SELECT CASE WHEN NEW.id != OLD.id AND EXISTS (
                    SELECT 1 FROM shop_items child
                    WHERE child.option_of_id = OLD.id
                ) THEN RAISE(ABORT, 'a root with options cannot change id') END;
                SELECT CASE WHEN NEW.guild_id != OLD.guild_id AND EXISTS (
                    SELECT 1 FROM shop_items child
                    WHERE child.option_of_id = OLD.id
                ) THEN RAISE(ABORT, 'a root with options cannot change guild') END;
            END
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS shop_item_option_delete_guard
            BEFORE DELETE ON shop_items
            WHEN EXISTS (
                SELECT 1 FROM shop_items child
                WHERE child.option_of_id = OLD.id
            )
            BEGIN
                SELECT RAISE(ABORT, 'root products with options cannot be deleted');
            END
        """)
        await db.commit()

        # Rank Card foundation: item_catalog is the single, source-
        # agnostic place the future card renderer (and /inventory)
        # resolve an item's icon/rarity/value from — keyed by
        # (guild_id, item_name), NOT by shop_items.id, matching how
        # inventory_items already references items purely by name
        # (a purchased item's inventory row already survives the shop
        # listing being edited/deleted; this follows the same loose
        # coupling). Auto-populated whenever a shop item is saved
        # (see dashboard/api/economy_shop.py); items granted only via
        # events/minigames/missions simply have no row here yet and
        # fall back to rarity='common', no icon — a deliberate,
        # documented gap (no admin UI for that yet, per Dark: "not
        # now"), not an oversight.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS item_catalog (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id       INTEGER NOT NULL,
                item_name      TEXT NOT NULL,
                icon_url       TEXT,
                rarity         TEXT NOT NULL DEFAULT 'common',
                value_currency TEXT,
                value_amount   INTEGER,
                updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(guild_id, item_name)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ic_guild
            ON item_catalog(guild_id)
        """)

        # Rank Card foundation: equipped_roles tracks, per member, the
        # ONE role/temp_role-type inventory item currently "worn" —
        # single row per (guild_id, user_id) by design (PK enforces
        # it), since only one purchased/won cosmetic role can be
        # equipped at a time (locked with Dark: equipping swaps the
        # actual Discord role, doesn't just relabel something).
        # Materialized here rather than derived by scanning
        # member.roles at read time, matching how the rest of this
        # project caches live-ish state in the DB instead of
        # re-deriving it from Discord on every read (twitch_config.
        # is_live, youtube_config.live_video_id, etc).
        await db.execute("""
            CREATE TABLE IF NOT EXISTS equipped_roles (
                guild_id    INTEGER NOT NULL,
                user_id     INTEGER NOT NULL,
                item_name   TEXT NOT NULL,
                role_id     INTEGER NOT NULL,
                entry_key   TEXT,
                equipped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        # Timed ownership: the single equip slot must be able to say WHICH
        # ownership record it is wearing. `item_name` cannot — a permanent and
        # a timed "Ocean Blue" share it. Additive and idempotent; NULL on
        # pre-existing rows, which `get_equipped()` reads as "legacy permanent
        # ownership, match by name".
        cursor = await db.execute("PRAGMA table_info(equipped_roles)")
        if "entry_key" not in {c[1] for c in await cursor.fetchall()}:
            try:
                await add_column_if_missing(db, 'equipped_roles', 'entry_key', 'TEXT')
            except Exception as e:
                # Concurrent init_db(): the bot process and the dashboard
                # process both run init_db(), and on a first deploy both
                # reach this migration before either has committed it. Each
                # one's PRAGMA above therefore sees no entry_key, and each
                # one issues the ALTER. ALTER TABLE takes a write lock, so
                # the loser of that race gets
                # "duplicate column name: entry_key" -- the winner already
                # added the exact column we were about to add. That is the
                # migration succeeding, not failing, and aborting startup
                # there would kill a process at the one moment the schema
                # most needs to be brought up to date.
                #
                # Accept it only after proving the column is really there,
                # and let every other error abort startup exactly as before.
                if "duplicate column name" not in str(e).lower():
                    raise RuntimeError(
                        "Required migration equipped_roles.entry_key failed; "
                        "startup aborted to protect ownership identity"
                    ) from e
                cursor = await db.execute(
                    "PRAGMA table_info(equipped_roles)")
                if "entry_key" not in {c[1] for c in await cursor.fetchall()}:
                    raise RuntimeError(
                        "Required migration equipped_roles.entry_key reported "
                        "a duplicate column, but the column is still absent; "
                        "startup aborted to protect ownership identity"
                    ) from e

        # Role-observation metadata for the equip slot: what the operation that
        # wrote this row OBSERVED about the Discord role at that moment.
        #
        #   role_added           1 = the role was seen absent and an add-role
        #                            request was issued and returned;
        #                        0 = the role was already on the member, so no
        #                            add was sent;
        #                        NULL = unknown (rows written before this
        #                            column, and writers that cannot establish
        #                            it).
        #   role_added_role_id   the Discord role that observation is about.
        #
        # It is NOT proof of ownership: someone else can grant the same role
        # later and nothing on Discord records who did. It is bound to the role
        # on purpose — a writer that only knows the old columns (an older
        # `record_equipped`, a rollback deploy) updates `role_id` and leaves
        # these two behind, and a value recorded for a DIFFERENT role must read
        # as unknown rather than as permission to strip the new one. Only a row
        # whose `role_added_role_id` equals its `role_id` is trusted; the same
        # role under a new item/entry keeps the observation, because the
        # Discord role itself never changed hands.
        #
        # Nullable with no default, so every pre-existing row is NULL ("unknown")
        # and no historical ownership is invented. Nothing backfills it.
        try:
            await add_column_if_missing(db, 'equipped_roles', 'role_added',
                                        'INTEGER')
            await add_column_if_missing(db, 'equipped_roles',
                                        'role_added_role_id', 'INTEGER')
        except Exception as e:
            # Same concurrent-init_db() race as entry_key above: the bot and
            # the dashboard both migrate. add_column_if_missing() already
            # tolerates a verified duplicate-column winner and re-raises
            # everything else, so reaching here means the schema is not what
            # the equip slot needs.
            raise RuntimeError(
                "Required migration equipped_roles.role_added / "
                "role_added_role_id failed; startup aborted to protect role "
                "ownership decisions"
            ) from e

        # Wallet pass: equipped_titles is the Title equip slot. It is a
        # SEPARATE table from equipped_roles on purpose — the locked
        # project decision is that the Title slot is independent from
        # the Discord Role slot (a member wears one of each, and
        # equipping a title must never disturb an equipped role).
        # equipped_roles couldn't have carried it: its PK is
        # (guild_id, user_id) with a NOT NULL role_id, so a title would
        # have had to fake a role_id or force that constraint to be
        # relaxed, weakening the single-role invariant it exists to
        # protect. Same shape (one row per member = at most one
        # equipped title), zero impact on existing rows. Ownership
        # still lives in inventory_items (item_type='title'); this
        # table only records WHICH owned title is worn — see
        # utils/title_engine.py.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS equipped_titles (
                guild_id    INTEGER NOT NULL,
                user_id     INTEGER NOT NULL,
                item_name   TEXT NOT NULL,
                equipped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id)
            )
        """)

        # Wallet pass: a shop item of type='potion' is a CONSUMABLE that
        # lands in the buyer's inventory and applies its effect only
        # when used, unlike type='xp_boost' which fires immediately at
        # purchase and never reaches inventory. It reuses the existing
        # xp_boost_multiplier + duration_hours columns for its effect
        # parameters, so no new columns were needed at all — this
        # comment exists to record that reuse rather than to document a
        # migration. type='title' likewise needs no new column: a title
        # is name + icon + rarity, all of which shop_items already has.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS purchase_history (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id          INTEGER NOT NULL,
                user_id           INTEGER NOT NULL,
                user_display_name TEXT NOT NULL,
                item_id           INTEGER NOT NULL,
                item_name         TEXT NOT NULL,
                price_paid        INTEGER NOT NULL,
                purchased_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at        TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ph_guild
            ON purchase_history(guild_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ph_user
            ON purchase_history(user_id)
        """)

        try:
            cursor = await db.execute("PRAGMA table_info(purchase_history)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "currency_paid" not in cols:
                await add_column_if_missing(db, 'purchase_history', 'currency_paid', "TEXT DEFAULT 'balance'")
                await db.commit()
        except Exception as e:
            print(f"[MIGRATION] purchase_history.currency_paid: {e}")
            raise

        await db.execute("""
            CREATE TABLE IF NOT EXISTS temp_roles (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id    INTEGER NOT NULL,
                user_id     INTEGER NOT NULL,
                role_id     INTEGER NOT NULL,
                assigned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at  TIMESTAMP NOT NULL,
                source      TEXT DEFAULT 'shop'
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tr_expires
            ON temp_roles(expires_at)
        """)
        # Level-claim temp-role units. Shop purchases leave both columns
        # NULL, so their inserts and the expiry cleanup are unchanged.
        # A partial unique index lets a claim retry see units it already
        # wrote without blocking those NULL shop rows.
        try:
            cursor = await db.execute("PRAGMA table_info(temp_roles)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "claim_id" not in cols:
                await add_column_if_missing(db, 'temp_roles', 'claim_id', 'INTEGER')
            if "unit_index" not in cols:
                await add_column_if_missing(db, 'temp_roles', 'unit_index', 'INTEGER')
            await db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_temp_roles_claim_unit
                ON temp_roles(claim_id, unit_index)
                WHERE claim_id IS NOT NULL
            """)
            await db.commit()
        except Exception as e:
            print(f"[MIGRATION] temp_roles.claim_id: {e}")
            raise

        await db.execute("""
            CREATE TABLE IF NOT EXISTS transaction_ledger (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id         INTEGER NOT NULL,
                user_id          INTEGER NOT NULL,
                currency         TEXT NOT NULL,
                amount           INTEGER NOT NULL,
                balance_after    INTEGER,
                type             TEXT NOT NULL,
                reason           TEXT,
                source           TEXT DEFAULT 'system',
                related_user_id  INTEGER,
                reversed         INTEGER DEFAULT 0,
                reversed_at      TIMESTAMP,
                reversed_by      INTEGER,
                created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tl_guild
            ON transaction_ledger(guild_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tl_guild_user
            ON transaction_ledger(guild_id, user_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tl_date
            ON transaction_ledger(created_at)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS inventory_items (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                item_name  TEXT NOT NULL,
                item_type  TEXT DEFAULT 'custom',
                quantity   INTEGER NOT NULL DEFAULT 0,
                metadata   TEXT,
                source     TEXT DEFAULT 'system',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(guild_id, user_id, item_name)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_inv_guild_user
            ON inventory_items(guild_id, user_id)
        """)

        # Future-facing inventory activity. Existing ownership is not backfilled.
        from utils.inventory_activity import SCHEMA as INVENTORY_ACTIVITY_SCHEMA
        for _statement in INVENTORY_ACTIVITY_SCHEMA:
            await db.execute(_statement)

        # Earned rewards the Inventory refused over a name clash, kept until
        # they can be delivered (utils/pending_rewards.py). A new table only:
        # nothing existing is altered or backfilled.
        from utils.pending_rewards import SCHEMA as PENDING_REWARDS_SCHEMA
        for _statement in PENDING_REWARDS_SCHEMA:
            await db.execute(_statement)

        # Level/reward provenance, operation journal and the per-member
        # coordination lease (utils/level_ops.py). Created here so a normal boot
        # has them, and created lazily by level_ops.ensure_tables() for a
        # database that predates them.
        from utils.level_ops import SCHEMA as LEVEL_OPS_SCHEMA
        for _statement in LEVEL_OPS_SCHEMA:
            await db.execute(_statement)
        await db.commit()

        await db.execute("""
            CREATE TABLE IF NOT EXISTS temp_bans (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id    INTEGER NOT NULL,
                user_id     INTEGER NOT NULL,
                banned_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at  TIMESTAMP NOT NULL,
                reason      TEXT,
                source      TEXT DEFAULT 'auto-threshold'
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tb_expires
            ON temp_bans(expires_at)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tb_guild_user
            ON temp_bans(guild_id, user_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id              INTEGER NOT NULL,
                title                 TEXT NOT NULL,
                description           TEXT,
                type                  TEXT NOT NULL,
                reward_type           TEXT NOT NULL,
                reward_value          TEXT NOT NULL,
                reward_duration_hours INTEGER,
                max_winners           INTEGER DEFAULT 3,
                channel_id            INTEGER,
                schedule_type         TEXT DEFAULT 'manual',
                schedule_time         TIMESTAMP,
                random_min_hours      INTEGER,
                random_max_hours      INTEGER,
                embed_data            TEXT,
                enabled               INTEGER DEFAULT 1,
                created_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ev_guild
            ON events(guild_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS event_winners (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id          INTEGER NOT NULL,
                guild_id          INTEGER NOT NULL,
                user_id           INTEGER NOT NULL,
                user_display_name TEXT NOT NULL,
                won_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS youtube_config (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id            INTEGER NOT NULL,
                youtube_channel_url TEXT NOT NULL,
                youtube_channel_id  TEXT,
                discord_channel_id  INTEGER NOT NULL,
                custom_message      TEXT,
                embed_data          TEXT,
                ping_role_id        INTEGER,
                check_interval_min  INTEGER DEFAULT 10,
                last_video_id       TEXT,
                enabled             INTEGER DEFAULT 1,
                created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS twitch_config (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id            INTEGER NOT NULL,
                twitch_username     TEXT NOT NULL,
                discord_channel_id  INTEGER NOT NULL,
                custom_message      TEXT DEFAULT '🔴 {streamer} is LIVE!',
                embed_data          TEXT,
                ping_role_id        INTEGER,
                give_role_id        INTEGER,
                role_duration_hours INTEGER,
                is_live             INTEGER DEFAULT 0,
                enabled             INTEGER DEFAULT 1,
                created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS ticket_settings (
                guild_id              INTEGER PRIMARY KEY,
                enabled               INTEGER DEFAULT 1,
                max_per_user          INTEGER DEFAULT 1,
                auto_close_hours      INTEGER DEFAULT 0,
                save_transcripts      INTEGER DEFAULT 1,
                transcript_channel_id INTEGER,
                support_role_id       INTEGER,
                name_format           TEXT DEFAULT 'ticket-{number}',
                updated_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS ticket_categories (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id          INTEGER NOT NULL,
                name              TEXT NOT NULL,
                emoji             TEXT DEFAULT '🎫',
                viewer_roles      TEXT DEFAULT '[]',
                closer_roles      TEXT DEFAULT '[]',
                auto_assign_roles TEXT DEFAULT '[]',
                open_embed        TEXT DEFAULT '{}',
                enabled           INTEGER DEFAULT 1,
                sort_order        INTEGER DEFAULT 0,
                created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tc_guild
            ON ticket_categories(guild_id)
        """)

        # TASK 4 — Ticket Config: "who can open this category" gate.
        # Without this, every enabled category was shown to every
        # member with no way to restrict it — TicketTool-style configs
        # always let you gate a ticket type behind a role (e.g. only
        # @Verified can open "Ban Appeal"). NULL = open to everyone,
        # same as today's behavior, so this is additive/non-breaking.
        try:
            cursor = await db.execute("PRAGMA table_info(ticket_categories)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "required_role_id" not in cols:
                await add_column_if_missing(db, 'ticket_categories', 'required_role_id', 'INTEGER')
                await db.commit()
        except Exception as e:
            print(f"[MIGRATION] ticket_categories.required_role_id: {e}")
            raise

        await db.execute("""
            CREATE TABLE IF NOT EXISTS ticket_panels (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                name       TEXT,
                channel_id INTEGER,
                embed_data TEXT DEFAULT '{}',
                buttons    TEXT DEFAULT '[]',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tp_guild
            ON ticket_panels(guild_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS ticket_ratings (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                ticket_id  INTEGER,
                user_id    INTEGER NOT NULL,
                rating     INTEGER NOT NULL,
                comment    TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_trat_guild
            ON ticket_ratings(guild_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS report_config (
                guild_id          INTEGER PRIMARY KEY,
                enabled           INTEGER DEFAULT 0,
                report_channel_id INTEGER,
                staff_role_id     INTEGER,
                updated_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS reports (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id           INTEGER NOT NULL,
                reporter_id        INTEGER NOT NULL,
                reporter_name      TEXT NOT NULL,
                reported_user_id   INTEGER NOT NULL,
                reported_user_name TEXT NOT NULL,
                message_id         INTEGER NOT NULL,
                channel_id         INTEGER NOT NULL,
                report_message_id  INTEGER,
                report_channel_id  INTEGER,
                message_content    TEXT,
                message_jump_url   TEXT,
                reason             TEXT,
                status             TEXT DEFAULT 'open',
                created_at         TEXT
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_reports_guild
            ON reports(guild_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_reports_status
            ON reports(guild_id, status)
        """)

        # Migration: Add resolved_by tracking for reports
        try:
            cursor = await db.execute("PRAGMA table_info(reports)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "resolved_by_id" not in cols:
                await add_column_if_missing(db, 'reports', 'resolved_by_id', 'INTEGER')
                await db.commit()
            if "resolved_by_name" not in cols:
                await add_column_if_missing(db, 'reports', 'resolved_by_name', 'TEXT')
                await db.commit()
        except Exception as e:
            print(f"[MIGRATION] reports.resolved_by: {e}")
            raise

        await db.execute("""
            CREATE TABLE IF NOT EXISTS bot_status (
                id                INTEGER PRIMARY KEY CHECK (id = 1),
                started_at        TEXT,
                last_heartbeat    TEXT,
                guild_count       INTEGER DEFAULT 0,
                latency_ms        INTEGER DEFAULT 0,
                loaded_cogs       TEXT DEFAULT '[]',
                failed_cogs       TEXT DEFAULT '[]',
                last_error        TEXT,
                last_error_at     TEXT,
                discord_py_version TEXT,
                python_version    TEXT
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS bot_guilds (
                guild_id        INTEGER PRIMARY KEY,
                name            TEXT NOT NULL DEFAULT 'Unknown Server',
                icon            TEXT,
                owner_id        INTEGER DEFAULT 0,
                member_count    INTEGER DEFAULT 0,
                synced_at       TEXT NOT NULL
            )
        """)

        # Persistent owner/developer-initiated blocklist (utils/guild_blocklist.py).
        # Rows here mean "the bot must never stay in this guild": on_guild_join
        # leaves immediately and a startup sweep leaves any already-connected
        # blocked guild. CREATE IF NOT EXISTS keeps re-inits safe; nothing here
        # ever deletes guild economy/inventory/level/settings data.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS blocked_guilds (
                guild_id        INTEGER PRIMARY KEY,
                guild_name      TEXT NOT NULL DEFAULT '',
                reason          TEXT,
                blocked_at      TEXT NOT NULL,
                blocked_by      INTEGER NOT NULL
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS bot_sync_state (
                key             TEXT PRIMARY KEY,
                value           TEXT,
                updated_at      TEXT NOT NULL
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS dashboard_users (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id         INTEGER NOT NULL,
                user_id          INTEGER NOT NULL,
                permission_level TEXT NOT NULL,
                added_by         INTEGER,
                added_by_name    TEXT,
                enabled          INTEGER DEFAULT 1,
                added_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_du_guild
            ON dashboard_users(guild_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_du_user
            ON dashboard_users(user_id)
        """)

        # SECURITY / DATA-INTEGRITY FIX (dark-fixes pass #7):
        # dashboard_users had NO unique constraint on (guild_id,
        # user_id) — only the surrogate `id` AUTOINCREMENT column was
        # unique. Two places relied on "INSERT OR IGNORE" actually
        # ignoring a duplicate (guild_id, user_id) pair:
        #   - ensure_owner_access(), called from init_db() on EVERY
        #     process start (bot AND dashboard both call init_db())
        #   - add_guild_owner(), called from on_guild_join and the
        #     select_guild() auto-grant path
        # Without a real UNIQUE index, "INSERT OR IGNORE" never had
        # anything to conflict against, so a new surrogate-keyed row
        # was silently inserted every single time — meaning the owner
        # accumulated a fresh duplicate `dashboard_users` row on every
        # bot/dashboard restart.
        #
        # This directly broke "Remove User" in the dashboard
        # (config_access()'s remove_user()): that route deletes by a
        # single surrogate `id`, so removing one duplicate row left
        # every other duplicate (still enabled=1, same guild_id +
        # user_id) granting that user access — access revocation
        # silently failed to actually revoke anything as soon as more
        # than one duplicate existed, which was virtually guaranteed
        # for the owner given the every-restart insert above.
        #
        # Migration: dedupe first (a real UNIQUE index creation fails
        # outright if duplicate rows already exist on disk), keeping
        # one row per (guild_id, user_id) — preferring 'owner' over
        # 'admin' over 'moderator' if levels ever differed across
        # duplicates, then the highest id (most recent) as a
        # tiebreaker — then create the UNIQUE index. From this point
        # forward every existing "INSERT OR IGNORE ... dashboard_users"
        # call site (ensure_owner_access, add_guild_owner) actually
        # ignores true duplicates instead of accumulating new rows,
        # and a single "Remove User" delete is guaranteed to be the
        # only row for that (guild_id, user_id) pair.
        try:
            cursor = await db.execute("""
                SELECT COUNT(*) FROM (
                    SELECT guild_id, user_id FROM dashboard_users
                    GROUP BY guild_id, user_id HAVING COUNT(*) > 1
                )
            """)
            dup_groups = (await cursor.fetchone())[0]

            if dup_groups:
                await db.execute("""
                    DELETE FROM dashboard_users
                    WHERE id NOT IN (
                        SELECT id FROM (
                            SELECT id,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY guild_id, user_id
                                       ORDER BY
                                           CASE permission_level
                                               WHEN 'owner' THEN 0
                                               WHEN 'admin' THEN 1
                                               WHEN 'moderator' THEN 2
                                               ELSE 3
                                           END ASC,
                                           id DESC
                                   ) AS rn
                            FROM dashboard_users
                        )
                        WHERE rn = 1
                    )
                """)
                await db.commit()
                print(f"[MIGRATION] dashboard_users: deduped "
                      f"{dup_groups} (guild_id, user_id) group(s) "
                      f"with duplicate rows")

            await db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_du_unique
                ON dashboard_users(guild_id, user_id)
            """)
            await db.commit()
        except Exception as e:
            print(f"[MIGRATION] dashboard_users unique index: {e}")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS dashboard_oauth_tokens (
                oauth_session_id        TEXT PRIMARY KEY,
                user_id                 INTEGER NOT NULL,
                encrypted_access_token  TEXT NOT NULL,
                encrypted_refresh_token TEXT,
                scopes                  TEXT NOT NULL,
                token_expires_at        INTEGER NOT NULL,
                session_expires_at      INTEGER NOT NULL,
                updated_at              INTEGER NOT NULL
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_oauth_tokens_session_exp
            ON dashboard_oauth_tokens(session_expires_at)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS command_access_policies (
                guild_id           INTEGER NOT NULL,
                command_name       TEXT NOT NULL,
                discord_command_id TEXT NOT NULL,
                access_mode        TEXT NOT NULL
                                   CHECK (access_mode IN ('everyone', 'administrators', 'roles')),
                role_ids_json      TEXT NOT NULL DEFAULT '[]',
                updated_by         INTEGER NOT NULL,
                updated_at         TEXT NOT NULL,
                PRIMARY KEY (guild_id, command_name)
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id          INTEGER NOT NULL,
                user_id           INTEGER NOT NULL,
                user_display_name TEXT NOT NULL,
                target_id         INTEGER,
                target_name       TEXT,
                action            TEXT NOT NULL,
                details           TEXT,
                page              TEXT,
                ip_address        TEXT,
                created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_al_guild
            ON audit_log(guild_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_al_date
            ON audit_log(created_at)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS command_toggles (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id              INTEGER NOT NULL,
                command_name          TEXT NOT NULL,
                enabled               INTEGER DEFAULT 1,
                allowed_roles         TEXT,
                allowed_channels      TEXT,
                cooldown_seconds      INTEGER DEFAULT 0,
                aliases               TEXT,
                enabled_roles         TEXT,
                disabled_roles        TEXT,
                enabled_channels      TEXT,
                disabled_channels     TEXT,
                delete_user_msg       INTEGER DEFAULT 0,
                delete_bot_reply      INTEGER DEFAULT 0,
                delete_bot_after      INTEGER DEFAULT 0,
                custom_cooldown       TEXT,
                success_message       TEXT,
                error_message         TEXT,
                ephemeral             INTEGER DEFAULT 0,
                dm_response           INTEGER DEFAULT 0,
                bypass_cooldown_roles TEXT,
                require_permission    TEXT,
                owner_only            INTEGER DEFAULT 0,
                cmd_emoji             TEXT,
                category_color        TEXT,
                hide_from_help        INTEGER DEFAULT 0,
                updated_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(guild_id, command_name)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ct_guild
            ON command_toggles(guild_id)
        """)
        # Ensure unique index exists for ON CONFLICT(guild_id, command_name) UPSERT queries
        await db.execute("""
            DELETE FROM command_toggles
            WHERE id NOT IN (
                SELECT MAX(id)
                FROM command_toggles
                GROUP BY guild_id, command_name
            )
        """)
        await db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_ct_guild_cmd
            ON command_toggles(guild_id, command_name)
        """)
        # Clean up legacy/removed fun commands, work command, and non-existent ghost commands
        await db.execute("""
            DELETE FROM command_toggles
            WHERE command_name IN (
                'work', 'hug', 'pat', 'slap', 'kiss', 'poke',
                'cuddle', 'wave', 'bite', 'cry', 'dance', 'highfive',
                '8ball', 'coinflip', 'buy', 'event_end',
                'ticket_claim', 'ticket_transfer'
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_messages (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id        INTEGER NOT NULL,
                channel_id      INTEGER NOT NULL,
                message_text    TEXT,
                embed_data      TEXT,
                send_at         TIMESTAMP NOT NULL,
                repeat_type     TEXT,
                repeat_interval INTEGER,
                last_sent       TIMESTAMP,
                enabled         INTEGER DEFAULT 1,
                created_by      INTEGER NOT NULL,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS backup_log (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                filename   TEXT NOT NULL,
                size_bytes INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Server Tags — Tag-Loyalty Missions + Cross-Server Join Reward.
        # Both features read/write these tables via cogs/tagmissions.py
        # and cogs/tagpartners.py, which are otherwise self-contained
        # (they grant rewards through the existing utils/reward_engine.py,
        # same as every other reward source in this project).
        await db.execute("""
            CREATE TABLE IF NOT EXISTS tag_missions (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id              INTEGER NOT NULL,
                title                 TEXT NOT NULL,
                confirm_message       TEXT NOT NULL DEFAULT 'Confirmed — wait until the mission ends to receive your prize.',
                not_wearing_message   TEXT NOT NULL DEFAULT 'You need to be wearing this server''s tag to confirm.',
                success_message       TEXT NOT NULL DEFAULT 'Mission complete! Your reward has been sent.',
                failure_message       TEXT NOT NULL DEFAULT 'You removed the server tag before the mission ended — no reward this time.',
                already_message       TEXT NOT NULL DEFAULT 'You already confirmed participation in this mission.',
                reward_type           TEXT NOT NULL,
                reward_amount         TEXT,
                reward_role_id        INTEGER,
                reward_duration_hours INTEGER,
                channel_id            INTEGER,
                message_id            INTEGER,
                starts_at             TIMESTAMP NOT NULL,
                ends_at               TIMESTAMP NOT NULL,
                status                TEXT NOT NULL DEFAULT 'scheduled',
                created_by            INTEGER,
                created_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tagm_guild
            ON tag_missions(guild_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS tag_mission_participants (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                mission_id   INTEGER NOT NULL,
                guild_id     INTEGER NOT NULL,
                user_id      INTEGER NOT NULL,
                confirmed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                outcome      TEXT,
                resolved_at  TIMESTAMP,
                UNIQUE(mission_id, user_id)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tagmp_guild
            ON tag_mission_participants(guild_id, mission_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS tag_partner_rewards (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id         INTEGER NOT NULL,
                partner_guild_id INTEGER NOT NULL,
                partner_label    TEXT,
                reward_type      TEXT NOT NULL,
                reward_amount    TEXT,
                reward_role_id   INTEGER,
                welcome_message  TEXT,
                enabled          INTEGER DEFAULT 1,
                created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(guild_id, partner_guild_id)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_tagpr_guild
            ON tag_partner_rewards(guild_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS tag_join_reward_log (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id         INTEGER NOT NULL,
                partner_guild_id INTEGER NOT NULL,
                user_id          INTEGER NOT NULL,
                rewarded_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(guild_id, partner_guild_id, user_id)
            )
        """)

        # SECURITY / CORRECTNESS FIX: twitch_config.give_role_id used to
        # grant the "live" role to whichever guild member happened to be
        # first in Discord's member iteration order — there was no
        # stored link between a Twitch username and the Discord member
        # who owns it. This column is that missing link, set via
        # /twitch_setup's new `streamer` option or the dashboard; the
        # role grant is skipped (not guessed) when it's unset.
        try:
            cursor = await db.execute("PRAGMA table_info(twitch_config)")
            cols = [c[1] for c in await cursor.fetchall()]
            if "discord_user_id" not in cols:
                await add_column_if_missing(db, 'twitch_config', 'discord_user_id', 'INTEGER')
                await db.commit()
        except Exception as e:
            print(f"[MIGRATION] twitch_config.discord_user_id: {e}")
            raise

        await db.commit()

        # SUPER-ADMIN BYPASS MIGRATION: the old ensure_owner_access()
        # (removed) used to auto-seed the developer (OWNER_DISCORD_ID)
        # as a visible 'owner' dashboard_users row in every guild.
        # That's replaced by a guild-blind bypass (see
        # dashboard/permissions.py's is_trusted_super_admin) that
        # never writes a row at all, so the developer stays out of
        # Current Access. This is a one-time cleanup of rows that old
        # mechanism already wrote — scoped to the legacy 'auto-setup'
        # label specifically, so it can never touch the NEW per-guild
        # real-owner rows add_guild_owner() writes going forward
        # (those use a different label, 'guild-owner-sync', precisely
        # so this cleanup can't collide with a guild the developer
        # happens to genuinely, personally own on Discord too). Safe
        # to leave running forever — a no-op once the legacy rows are
        # gone.
        try:
            legacy_count = 0
            # Every bot-wide trusted ID (OWNER_ID and DEV_ID), not just the first: the
            # old mechanism seeded whichever ID was OWNER_ID at the time, and OWNER_ID
            # may since have moved to a different person.
            for _trusted_id in sorted(TRUSTED_DISCORD_IDS):
                cursor = await db.execute("""
                    SELECT COUNT(*) FROM dashboard_users
                    WHERE user_id = ? AND added_by_name = 'auto-setup'
                """, (_trusted_id,))
                legacy_count += (await cursor.fetchone())[0]
            if legacy_count:
                for _trusted_id in sorted(TRUSTED_DISCORD_IDS):
                    await db.execute("""
                        DELETE FROM dashboard_users
                        WHERE user_id = ? AND added_by_name = 'auto-setup'
                    """, (_trusted_id,))
                await db.commit()
                print(f"[MIGRATION] Removed {legacy_count} legacy "
                      f"auto-setup dashboard_users row(s) for the "
                      f"developer — access is now via the guild-blind "
                      f"bypass, not a DB row.")
        except Exception as e:
            print(f"[MIGRATION] developer legacy row cleanup: {e}")

    from utils.level_claims import backfill_legacy_claims, ensure_tables
    await migrate_reaction_roles()
    await ensure_tables()
    await backfill_legacy_claims()

    # Read-only Discord recovery for interrupted/uncertain emoji creates. This
    # is scheduled, never awaited: startup does not block on the network and no
    # startup path may create or delete Discord resources.
    from utils.shop_emoji import schedule_startup_reconciliation
    schedule_startup_reconciliation()

    print("✅ Database initialized — all tables ready")
    print(f"✅ Developer bypass active for user ID(s): "
          f"{', '.join(str(i) for i in sorted(DEV_DISCORD_IDS))} "
          f"(guild-blind, never written to dashboard_users)")
    if VISIBLE_OWNER_IDS:
        print(f"✅ Bot owner ID(s) with visible Access rows: "
              f"{', '.join(str(i) for i in VISIBLE_OWNER_IDS)}")


async def add_guild_owner(guild_id: int, owner_discord_id: int, *,
                          revoke_previous: bool = True):
    """
    Grants dashboard 'owner' access to a guild's REAL Discord server
    owner (guild.owner_id, passed in by the caller — this file has no
    live Discord data of its own). Not used for the developer's own
    access anymore — see dashboard/permissions.py's guild-blind
    super-admin bypass, which never writes a dashboard_users row.
    added_by_name is 'guild-owner-sync', deliberately distinct from
    the legacy 'auto-setup' label the old (removed)
    ensure_owner_access() used to write, so init_db()'s one-time
    cleanup of THOSE rows can never collide with a fresh row here.
    """
    if int(owner_discord_id or 0) <= 0:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            # Revoke only rows created by guild-ownership synchronization.
            # Manually granted entries and bot-wide trusted owners retain their
            # own lifecycle. Visible bot owners are added with
            # revoke_previous=False so they cannot evict the Discord guild owner.
            if revoke_previous:
                trusted = sorted(TRUSTED_DISCORD_IDS)
                placeholders = ",".join("?" for _ in trusted)
                await db.execute(f"""
                    UPDATE dashboard_users SET enabled = 0
                    WHERE guild_id = ? AND permission_level = 'owner'
                      AND added_by_name = 'guild-owner-sync' AND user_id <> ?
                      AND user_id NOT IN ({placeholders})
                """, (guild_id, owner_discord_id, *trusted))
            # INSERT-or-IGNORE for manual rows: an existing manual grant is never
            # rewritten or re-provenanced (so it survives an ownership change).
            # Only a sync-owned row that an earlier transfer disabled is revived.
            await db.execute("""
                INSERT INTO dashboard_users
                    (guild_id, user_id, permission_level,
                     added_by_name, enabled)
                VALUES (?, ?, 'owner', 'guild-owner-sync', 1)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET enabled = 1
                WHERE dashboard_users.added_by_name = 'guild-owner-sync'
                  AND dashboard_users.permission_level = 'owner'
            """, (guild_id, owner_discord_id))
            await db.commit()
        except Exception:
            await db.execute("ROLLBACK")
            raise
    print(f"✅ Owner access granted for guild {guild_id} (owner={owner_discord_id})")


async def sync_bot_guilds(guild_data_list: list[dict], *, authoritative: bool = True, db_path: str = DB_PATH):
    """
    Atomically synchronizes bot_guilds rows from Gateway client state.

    - authoritative=True: complete snapshot. Upserts the given guilds and prunes every
      row not in the list (an empty list confirms a zero-guild bot and purges all rows).
    - authoritative=False: incomplete/unverified snapshot. Upserts only, never prunes.

    This function NEVER marks authorization ready: guilds_synced / bot_sync_lease are
    written only by restore_bot_sync_state(), which GuildLifecycleCoordinator calls
    after verifying the Gateway transport, reconciliation and pending mutations.
    Preserves known names/icons for temporarily unavailable guilds.
    Atomic via BEGIN TRANSACTION with rollback on error.
    """
    now = datetime.now(timezone.utc).isoformat()
    active_ids = []
    async with aiosqlite.connect(db_path) as db:
        try:
            await db.execute("BEGIN TRANSACTION")
            for g in guild_data_list:
                gid = int(g["guild_id"])
                active_ids.append(gid)
                raw_name = g.get("name")
                name = str(raw_name) if raw_name is not None else None
                icon = g.get("icon")
                owner_id = int(g.get("owner_id") or 0)
                member_count = int(g.get("member_count") or 0)
                await db.execute("""
                    INSERT INTO bot_guilds (guild_id, name, icon, owner_id, member_count, synced_at)
                    VALUES (?, COALESCE(?, 'Unknown Server'), ?, ?, ?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET
                        name = CASE WHEN ? IS NOT NULL AND ? != '' THEN ? ELSE bot_guilds.name END,
                        icon = COALESCE(excluded.icon, bot_guilds.icon),
                        owner_id = CASE WHEN excluded.owner_id > 0 THEN excluded.owner_id ELSE bot_guilds.owner_id END,
                        member_count = CASE WHEN excluded.member_count > 0 THEN excluded.member_count ELSE bot_guilds.member_count END,
                        synced_at = excluded.synced_at
                """, (gid, name, icon, owner_id, member_count, now, name, name, name))

            if authoritative:
                if active_ids:
                    placeholders = ",".join("?" for _ in active_ids)
                    await db.execute(f"DELETE FROM bot_guilds WHERE guild_id NOT IN ({placeholders})", active_ids)
                else:
                    # Confirmed authoritative zero-guild snapshot: purge stale records
                    await db.execute("DELETE FROM bot_guilds")

            await db.commit()
        except Exception:
            await db.rollback()
            raise


BOT_SYNC_LEASE_TTL_SECONDS = 45.0


class GuildAccessState(str, Enum):
    INSTALLED           = "INSTALLED"
    CONFIRMED_NO_ACCESS = "CONFIRMED_NO_ACCESS"
    INDETERMINATE       = "INDETERMINATE"


def _sync_state_is_valid(sync_val, lease_time_str) -> bool:
    """True only when guilds_synced == '1' and the heartbeat lease is fresh (<= 45s)."""
    if sync_val != '1' or not lease_time_str:
        return False
    try:
        lease_time = datetime.fromisoformat(lease_time_str)
    except (ValueError, TypeError):
        return False
    if lease_time.tzinfo is None:
        lease_time = lease_time.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - lease_time).total_seconds()
    return -5.0 <= age <= BOT_SYNC_LEASE_TTL_SECONDS


_SYNC_STATE_SQL = """
    (SELECT value FROM bot_sync_state WHERE key = 'guilds_synced'),
    (SELECT updated_at FROM bot_sync_state WHERE key = 'bot_sync_lease')
"""


async def check_bot_guild_access_atomic(guild_id: int | str, db_path: str = DB_PATH) -> GuildAccessState:
    """
    Evaluates synchronization readiness, lease freshness and guild membership in a
    SINGLE atomic SQLite read (one statement = one consistent snapshot). Any error
    or stale/unsynchronized state is INDETERMINATE, never a grant.
    """
    try:
        gid = int(guild_id)
    except (ValueError, TypeError):
        return GuildAccessState.CONFIRMED_NO_ACCESS

    try:
        async with aiosqlite.connect(db_path, timeout=5.0) as db:
            query = f"SELECT {_SYNC_STATE_SQL}, (SELECT 1 FROM bot_guilds WHERE guild_id = ?)"
            async with db.execute(query, (gid,)) as cursor:
                row = await cursor.fetchone()
        if not row or not _sync_state_is_valid(row[0], row[1]):
            return GuildAccessState.INDETERMINATE
        return GuildAccessState.INSTALLED if row[2] == 1 else GuildAccessState.CONFIRMED_NO_ACCESS
    except Exception:
        return GuildAccessState.INDETERMINATE


async def is_bot_sync_valid(db_path: str = DB_PATH) -> bool:
    """Whether bot synchronization is ready and its heartbeat lease is active (<= 45s)."""
    try:
        async with aiosqlite.connect(db_path, timeout=5.0) as db:
            async with db.execute(f"SELECT {_SYNC_STATE_SQL}") as cursor:
                row = await cursor.fetchone()
        return bool(row) and _sync_state_is_valid(row[0], row[1])
    except Exception:
        return False


async def touch_bot_sync_lease(db_path: str = DB_PATH) -> None:
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(db_path, timeout=5.0) as db:
        await db.execute("""
            INSERT INTO bot_sync_state (key, value, updated_at)
            VALUES ('bot_sync_lease', '1', ?)
            ON CONFLICT(key) DO UPDATE SET
                value = '1',
                updated_at = excluded.updated_at
        """, (now,))
        await db.commit()


async def invalidate_bot_sync_state(db_path: str = DB_PATH) -> None:
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(db_path, timeout=5.0) as db:
        await db.execute("""
            INSERT INTO bot_sync_state (key, value, updated_at)
            VALUES ('guilds_synced', '0', ?)
            ON CONFLICT(key) DO UPDATE SET
                value = '0',
                updated_at = excluded.updated_at
        """, (now,))
        await db.commit()


async def restore_bot_sync_state(db_path: str = DB_PATH) -> None:
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(db_path, timeout=5.0) as db:
        await db.execute("""
            INSERT INTO bot_sync_state (key, value, updated_at)
            VALUES ('guilds_synced', '1', ?)
            ON CONFLICT(key) DO UPDATE SET
                value = '1',
                updated_at = excluded.updated_at
        """, (now,))
        await db.execute("""
            INSERT INTO bot_sync_state (key, value, updated_at)
            VALUES ('bot_sync_lease', '1', ?)
            ON CONFLICT(key) DO UPDATE SET
                value = '1',
                updated_at = excluded.updated_at
        """, (now,))
        await db.commit()


async def record_bot_guild_join(guild_id: int, name: str, icon: str | None,
                                owner_id: int = 0, member_count: int = 0,
                                db_path: str = DB_PATH):
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(db_path) as db:
        await db.execute("""
            INSERT INTO bot_guilds (guild_id, name, icon, owner_id, member_count, synced_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                name = excluded.name,
                icon = excluded.icon,
                owner_id = excluded.owner_id,
                member_count = excluded.member_count,
                synced_at = excluded.synced_at
        """, (int(guild_id), str(name), icon, int(owner_id), int(member_count), now))
        await db.commit()


async def record_bot_guild_remove(guild_id: int, db_path: str = DB_PATH):
    async with aiosqlite.connect(db_path) as db:
        await db.execute("DELETE FROM bot_guilds WHERE guild_id = ?", (int(guild_id),))
        await db.commit()


async def record_bot_guild_update(guild_id: int, name: str, icon: str | None,
                                  db_path: str = DB_PATH, *,
                                  owner_id: int | None = None):
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(db_path) as db:
        await db.execute("""
            UPDATE bot_guilds
            SET name = ?, icon = ?, synced_at = ?,
                owner_id = COALESCE(?, owner_id)
            WHERE guild_id = ?
        """, (str(name), icon, now,
              int(owner_id) if owner_id is not None else None, int(guild_id)))
        await db.commit()


async def _read_bot_guild_rows(db) -> list[dict]:
    cursor = await db.execute("""
        SELECT guild_id, name, icon, owner_id, member_count, synced_at
        FROM bot_guilds
        ORDER BY name COLLATE NOCASE ASC
    """)
    return [
        {
            "id": str(row[0]),
            "id_num": row[0],
            "name": row[1],
            "icon": row[2],
            "owner_id": row[3],
            "member_count": row[4],
            "synced_at": row[5],
        }
        for row in await cursor.fetchall()
    ]


async def get_stored_bot_guilds(db_path: str = DB_PATH) -> list[dict]:
    async with aiosqlite.connect(db_path) as db:
        return await _read_bot_guild_rows(db)


async def get_bot_guilds_snapshot(db_path: str = DB_PATH) -> tuple[bool, list[dict]]:
    """
    (sync_valid, rows) read inside ONE read transaction, so the readiness flag and the
    guild rows always describe the same database state (no torn read between them).
    """
    async with aiosqlite.connect(db_path, timeout=5.0) as db:
        await db.execute("BEGIN")
        async with db.execute(f"SELECT {_SYNC_STATE_SQL}") as cursor:
            state = await cursor.fetchone()
        return _sync_state_is_valid(state[0], state[1]), await _read_bot_guild_rows(db)


if __name__ == "__main__":
    asyncio.run(init_db())
