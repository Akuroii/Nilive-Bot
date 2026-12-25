import contextlib
import datetime as _dt
import os
import threading
import time
import uuid
import shutil
import discord
from discord.ext import commands, tasks
from discord import app_commands
import aiosqlite
from database import DB_PATH
from utils.emoji import CHECK_EMOJI
from utils.task_lifecycle import ensure_started, wait_until_client_ready
from utils.backup_restore import verify_sqlite_database
from utils import backup_remote

try:  # POSIX only; Windows dev boxes fall back to an in-process lock
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

# FEATURE (dark-fixes pass #2): backup_log had a schema (database.py)
# with zero implementation anywhere — no backup mechanism existed at
# all, just an empty table waiting for rows nothing ever wrote. This
# cog is that missing mechanism: a daily automated DB backup, a manual
# trigger, and pruning so backups don't grow unbounded.
#
# Uses aiosqlite's Connection.backup() (wraps sqlite3's online backup
# API) rather than a raw file copy — a plain `cp` of a WAL-mode SQLite
# file while it's in use can capture the main file and WAL out of sync
# and produce a corrupt backup. The backup API is safe to run against
# a live, concurrently-written database.
#
# CAVEAT (Railway specifically): DB_PATH already lives on Railway's
# persistent volume (/app/data), so backups written next to it survive
# process restarts and redeploys. They do NOT protect against the
# volume itself being deleted — that would need off-volume storage
# (S3, etc.). See SECONDARY_BACKUP_DIR below for an optional mitigation.

BACKUP_DIR   = os.path.join(os.path.dirname(DB_PATH), "backups")
KEEP_BACKUPS = 7  # prune anything past the most recent N

# RELIABILITY FIX: backups previously lived exclusively under
# BACKUP_DIR, which is on the SAME persistent volume as the live
# database (DB_PATH). If that volume is ever lost (disk failure,
# accidental deletion, a redeploy that drops the mount), the last 7
# daily backups are destroyed right alongside the live DB — a backup
# strategy that shares a single point of failure with the thing it's
# backing up isn't a real safety net.
#
# SECONDARY_BACKUP_DIR is an optional escape hatch: if set to a path
# on a genuinely different volume/mount (a second disk, a mounted
# network share, anything not sharing physical storage with DB_PATH's
# volume), every backup is also copied there. Left unset, behavior is
# identical to before — this is additive, not a replacement for
# actually mounting a second location.
SECONDARY_BACKUP_DIR = os.getenv("SECONDARY_BACKUP_DIR", "").strip() or None

# --- Off-volume backups (Railway Bucket) -------------------------------------
# Configured purely through BACKUP_S3_* env vars (see utils/backup_remote.py and
# docs/BACKUP_RESTORE.md). Unset -> behaviour is exactly as before. Partly set
# -> treated as configured-but-broken: backups still run, are reported as
# NOT off-volume, and no local backup is ever pruned.
#
# Safety rules enforced here:
#   * upload only after the local copy passed PRAGMA integrity_check;
#   * a backup is only reported off-volume after the bucket copy was verified;
#   * with off-volume configured, a local backup is pruned only if the bucket
#     provably holds the same content (never on upload failure);
#   * a new backup is refused if it would leave too little free space on the
#     volume (a full volume breaks the live database, not just backups).
DEFAULT_MIN_FREE_MB = 32


def _parse_backup_min_free_mb(raw) -> int:
    """Parse BACKUP_MIN_FREE_MB without ever raising at import time.

    A bare int() here previously crashed bot startup on a malformed env
    value (and silently disabled the guard on a negative one). Missing,
    empty, non-numeric, zero and negative values fall back to the
    documented conservative DEFAULT_MIN_FREE_MB with a loud warning; only
    valid positive integers are honored.
    """
    if raw is None:
        return DEFAULT_MIN_FREE_MB
    text = str(raw).strip()
    if not text:
        print(f"[BACKUP][WARNING] BACKUP_MIN_FREE_MB is empty; using conservative "
              f"default {DEFAULT_MIN_FREE_MB} MiB", flush=True)
        return DEFAULT_MIN_FREE_MB
    try:
        value = int(text, 10)
    except (TypeError, ValueError):
        print(f"[BACKUP][WARNING] BACKUP_MIN_FREE_MB={raw!r} is not a valid integer; using "
              f"conservative default {DEFAULT_MIN_FREE_MB} MiB", flush=True)
        return DEFAULT_MIN_FREE_MB
    if value <= 0:
        print(f"[BACKUP][WARNING] BACKUP_MIN_FREE_MB={raw!r} must be positive; using "
              f"conservative default {DEFAULT_MIN_FREE_MB} MiB", flush=True)
        return DEFAULT_MIN_FREE_MB
    return value


MIN_FREE_MB = _parse_backup_min_free_mb(os.getenv("BACKUP_MIN_FREE_MB"))
MIN_FREE_BYTES_AFTER = MIN_FREE_MB * 1024 * 1024
_in_process_lock = threading.Lock()


class BackupInProgress(RuntimeError):
    """Another backup (bot loop, /backup_now or dashboard) is already running."""


class BackupSkipped(RuntimeError):
    """Backup refused to protect the live database (e.g. not enough free disk)."""


def _log(level: str, message: str) -> None:
    print(f"[BACKUP][{level}] {message}", flush=True)


@contextlib.contextmanager
def _exclusive_run():
    """Non-blocking mutual exclusion across threads AND processes (the dashboard
    triggers backups from a different process than the bot's daily loop)."""
    if fcntl is None:
        if not _in_process_lock.acquire(blocking=False):
            raise BackupInProgress("A backup is already running")
        try:
            yield
        finally:
            _in_process_lock.release()
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    handle = open(os.path.join(BACKUP_DIR, ".backup.lock"), "a+")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise BackupInProgress("A backup is already running") from None
        yield
    finally:
        handle.close()  # closing releases the flock


def _remote_state():
    """(config, error). (None, None) = not configured; (None, msg) = broken."""
    try:
        return backup_remote.load_config(), None
    except backup_remote.RemoteConfigError as exc:
        return None, str(exc)


def _check_free_space() -> None:
    try:
        needed = os.path.getsize(DB_PATH)
        wal = DB_PATH + "-wal"
        if os.path.exists(wal):
            needed += os.path.getsize(wal)
        # BACKUP_DIR is where the new backup lands, so this measures the
        # filesystem that matters (the bucket is NOT local disk).
        free = shutil.disk_usage(BACKUP_DIR).free
    except OSError as exc:
        # Storage state unknown: fail safe (refuse the new backup, delete
        # nothing) with an actionable message instead of a raw traceback.
        raise BackupSkipped(
            f"Could not determine free space for a safe backup ({exc}). "
            f"Existing backups were left untouched.") from exc
    if free < needed + MIN_FREE_BYTES_AFTER:
        raise BackupSkipped(
            f"Not enough free space on the volume for a safe backup "
            f"(free {free:,} B, need {needed + MIN_FREE_BYTES_AFTER:,} B). "
            f"Existing backups were left untouched.")


# The daily loop also fires once on every bot start, so a crash-looping or
# frequently redeployed bot would otherwise create (and upload) a full backup
# per restart. Scheduled runs skip when a backup this recent already exists;
# /backup_now and the dashboard button are never throttled by this.
MIN_SCHEDULED_INTERVAL = _dt.timedelta(hours=12)


async def _latest_backup_age():
    async with aiosqlite.connect(DB_PATH) as db:
        row = await (await db.execute("SELECT MAX(created_at) FROM backup_log")).fetchone()
    if not row or not row[0]:
        return None
    try:
        made = _dt.datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return None
    return _dt.datetime.now(_dt.timezone.utc) - made


async def _sync_remote(cfg, filename: str, dest_path: str) -> dict:
    """Upload + verify the new backup, upload any older local backups that have no
    verified bucket copy yet, then apply retention. Never raises."""
    out = {"ok": False, "error": None, "key": None, "healed": 0, "retention": None}
    try:
        up = await backup_remote.aupload_backup(cfg, dest_path)
    except Exception as exc:  # noqa: BLE001 - reported, local copy is kept
        out["error"] = str(exc)[:300]
        _log("ERROR", f"Off-volume upload of {filename} FAILED: {out['error']}. "
                      f"Local backup kept; the next run will retry.")
        return out
    out.update(ok=True, key=up["key"], status=up["status"])

    try:  # catch up older local backups (e.g. the 7 that predate the bucket)
        async with aiosqlite.connect(DB_PATH) as db:
            # No LIMIT: rows past KEEP_BACKUPS are exactly the files kept back
            # from pruning for lack of a bucket copy; they must get one.
            rows = await (await db.execute(
                "SELECT filename FROM backup_log ORDER BY created_at DESC")).fetchall()
        for (older,) in rows:
            path = os.path.join(BACKUP_DIR, older)
            if older == filename or not os.path.isfile(path):
                continue
            try:
                if not (await verify_sqlite_database(path))["ok"]:
                    _log("ERROR", f"Local backup {older} failed integrity_check; not uploaded")
                    continue
                if (await backup_remote.aupload_backup(cfg, path))["status"] == "uploaded":
                    out["healed"] += 1
            except Exception as exc:  # noqa: BLE001
                _log("WARN", f"Catch-up upload of {older} failed: {str(exc)[:200]}")
    except Exception as exc:  # noqa: BLE001
        _log("WARN", f"Catch-up scan failed: {str(exc)[:200]}")

    try:
        out["retention"] = await backup_remote.aapply_retention(cfg, required_key=up["key"])
    except Exception as exc:  # noqa: BLE001 - backup itself succeeded
        out["retention_error"] = str(exc)[:300]
        _log("WARN", f"Off-volume retention skipped: {out['retention_error']}")
    return out


async def _do_backup() -> dict:
    with _exclusive_run():
        return await _do_backup_locked()


async def _do_backup_locked() -> dict:
    os.makedirs(BACKUP_DIR, exist_ok=True)
    try:
        _check_free_space()
    except BackupSkipped:
        # Low space must not block SAFE cleanup: pruning (which only ever
        # deletes content-verified copies when a bucket is configured)
        # may free enough room. Attempt it, then judge the space again.
        early_cfg, early_err = _remote_state()
        await _prune_old_backups(
            early_cfg, remote_required=early_cfg is not None or bool(early_err))
        _check_free_space()  # still short -> BackupSkipped propagates, nothing new created
    # BUGFIX (caught by testing, not review): strftime at 1-second
    # resolution collided when two backups landed in the same second
    # (e.g. /backup_now fired twice quickly) — the second backup
    # silently overwrote the first's file on disk while backup_log
    # still recorded two separate rows pointing at the same filename.
    # That collision then fed a worse bug: pruning an old duplicate-
    # named row deleted the file a newer surviving row also pointed
    # to, wiping every backup on disk instead of just the oldest ones.
    # A short uuid suffix makes collisions practically impossible.
    filename = f"nero_backup_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.db"
    dest_path = os.path.join(BACKUP_DIR, filename)

    async with aiosqlite.connect(DB_PATH) as src:
        async with aiosqlite.connect(dest_path) as dst:
            await src.backup(dst)

    verification = await verify_sqlite_database(dest_path)
    if not verification["ok"]:
        try:
            os.remove(dest_path)
        except OSError:
            pass
        raise RuntimeError(f"Backup failed integrity_check: {verification['results']}")
    size_bytes = os.path.getsize(dest_path)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO backup_log (filename, size_bytes)
            VALUES (?, ?)
        """, (filename, size_bytes))
        await db.commit()

    # RELIABILITY FIX: best-effort copy to a second, operator-
    # configured location. Failure here must never break the primary
    # backup (which already succeeded above) or the calling command —
    # logged and swallowed, same defensive pattern as the rest of this
    # cog's error handling.
    secondary_ok = None
    if SECONDARY_BACKUP_DIR:
        try:
            os.makedirs(SECONDARY_BACKUP_DIR, exist_ok=True)
            secondary_path = os.path.join(SECONDARY_BACKUP_DIR, filename)
            shutil.copy2(dest_path, secondary_path)
            secondary_check = await verify_sqlite_database(secondary_path)
            if not secondary_check["ok"]:
                raise RuntimeError(f"Secondary backup failed integrity_check: {secondary_check['results']}")
            secondary_ok = True
        except Exception as e:
            print(f"[BACKUP] Secondary copy to {SECONDARY_BACKUP_DIR} failed: {e}")
            try:
                os.remove(os.path.join(SECONDARY_BACKUP_DIR, filename))
            except OSError:
                pass
            secondary_ok = False

    remote_cfg, remote_err = _remote_state()
    remote, remote_ok = None, None
    if remote_cfg is not None:
        remote = await _sync_remote(remote_cfg, filename, dest_path)
        remote_ok = remote["ok"]
    elif remote_err:
        remote = {"ok": False, "error": remote_err}
        remote_ok = False
        _log("ERROR", f"{remote_err}. Backup is NOT off-volume; local backups are protected from pruning.")

    await _prune_old_backups(remote_cfg, remote_required=remote_cfg is not None or bool(remote_err))
    return {"filename": filename, "size_bytes": size_bytes,
            "secondary_ok": secondary_ok, "verified": True,
            "remote_ok": remote_ok, "remote": remote}


async def _prune_old_backups(remote_cfg=None, remote_required: bool = False):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("""
            SELECT id, filename FROM backup_log
            ORDER BY created_at DESC
        """)
        rows = await cursor.fetchall()

        for row_id, filename in rows[KEEP_BACKUPS:]:
            path = os.path.join(BACKUP_DIR, filename)
            if remote_required:
                # Never delete the only remaining copy. Verify against
                # whichever local copy still exists (primary, else the
                # secondary): if the primary vanished, the secondary must
                # not be deleted on metadata faith either. Only when NO
                # local copy remains is there nothing left to protect and
                # the stale log row alone is cleaned up below.
                candidate = path if os.path.exists(path) else None
                if candidate is None and SECONDARY_BACKUP_DIR:
                    sec_candidate = os.path.join(SECONDARY_BACKUP_DIR, filename)
                    if os.path.exists(sec_candidate):
                        candidate = sec_candidate
                if candidate is not None:
                    confirmed = False
                    if remote_cfg is not None:
                        try:
                            confirmed = await backup_remote.ais_confirmed(remote_cfg, candidate)
                        except Exception as exc:  # noqa: BLE001
                            _log("WARN", f"Could not confirm off-volume copy of {filename}: {str(exc)[:200]}")
                    if not confirmed:
                        _log("WARN", f"Keeping local backup {filename}: no verified off-volume copy")
                        continue
            try:
                if os.path.exists(path):
                    os.remove(path)
            except Exception as e:
                print(f"[BACKUP] Failed to remove old backup {filename}: {e}")
            # Prune the secondary copy too, if configured — same
            # KEEP_BACKUPS retention window applies to both locations
            # so the secondary doesn't grow unbounded.
            if SECONDARY_BACKUP_DIR:
                sec_path = os.path.join(SECONDARY_BACKUP_DIR, filename)
                try:
                    if os.path.exists(sec_path):
                        os.remove(sec_path)
                except Exception as e:
                    print(f"[BACKUP] Failed to remove old secondary backup {filename}: {e}")
            await db.execute("DELETE FROM backup_log WHERE id = ?", (row_id,))
        await db.commit()


class Backup(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        ensure_started(self.daily_backup)

    def cog_unload(self):
        self.daily_backup.cancel()

    @tasks.loop(hours=24)
    async def daily_backup(self):
        try:
            age = await _latest_backup_age()
            if age is not None and age < MIN_SCHEDULED_INTERVAL:
                _log("INFO", f"Scheduled backup skipped: newest backup is only {int(age.total_seconds() // 60)} min old")
                return
            result = await _do_backup()
            print(f"[BACKUP] Created {result['filename']} "
                  f"({result['size_bytes']:,} bytes)"
                  + (" [+secondary]" if result.get("secondary_ok") else "")
                  + (" [+off-volume verified]" if result.get("remote_ok") else ""))
            if result.get("remote_ok") is False:
                _log("ERROR", "Daily backup is NOT off-volume (see error above)")
        except BackupInProgress:
            _log("WARN", "Daily backup skipped: another backup is already running")
        except BackupSkipped as e:
            _log("CRITICAL", str(e))
        except Exception as e:
            print(f"[BACKUP] Automated backup failed: {e}")

    @daily_backup.before_loop
    async def before_daily_backup(self):
        # Poll is_ready() instead of awaiting wait_until_ready(): this cog is
        # loaded before login(), where wait_until_ready() raises and kills the
        # loop task on arrival (see utils/task_lifecycle.py).
        await wait_until_client_ready(self.bot)

    @app_commands.command(name="backup_now",
                          description="Trigger an immediate DB backup (owner only)")
    async def backup_now(self, interaction: discord.Interaction):
        if not await self.bot.is_owner(interaction.user):
            await interaction.response.send_message(
                "Owner only.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            result = await _do_backup()
            sec_note = ""
            if SECONDARY_BACKUP_DIR:
                sec_note = (f" · secondary copy {CHECK_EMOJI}" if result.get("secondary_ok")
                            else " · ⚠️ secondary copy FAILED (check logs)")
            if result.get("remote_ok") is False:
                err = (result.get("remote") or {}).get("error") or "unknown error"
                await interaction.followup.send(
                    f"⚠️ Local backup created: `{result['filename']}` "
                    f"({result['size_bytes']:,} bytes){sec_note}\n"
                    f"❌ Off-volume upload FAILED: {err}\n"
                    f"The local copy is kept and the upload is retried on the next run.",
                    ephemeral=True)
                return
            if result.get("remote_ok"):
                sec_note += f" · off-volume copy {CHECK_EMOJI} verified"
            await interaction.followup.send(
                f"{CHECK_EMOJI} Backup created: `{result['filename']}` "
                f"({result['size_bytes']:,} bytes){sec_note}", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Backup failed: {e}", ephemeral=True)

    @app_commands.command(name="backup_list",
                          description="List recent DB backups (owner only)")
    async def backup_list(self, interaction: discord.Interaction):
        if not await self.bot.is_owner(interaction.user):
            await interaction.response.send_message(
                "Owner only.", ephemeral=True)
            return
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT filename, size_bytes, created_at FROM backup_log
                ORDER BY created_at DESC LIMIT 10
            """)
            rows = await cursor.fetchall()
        if not rows:
            await interaction.response.send_message(
                "No backups yet.", ephemeral=True)
            return
        embed = discord.Embed(title="💾 Recent Backups", color=0x5865F2)
        note = (f"\nSecondary location: `{SECONDARY_BACKUP_DIR}`"
                if SECONDARY_BACKUP_DIR else
                "\n⚠️ No SECONDARY_BACKUP_DIR configured — backups share "
                "a volume with the live DB. See cogs/backup.py notes.")
        remote_cfg, remote_err = _remote_state()
        if remote_cfg is not None:
            note += "\nOff-volume: Railway Bucket configured."
        elif remote_err:
            note += f"\n⚠️ Off-volume backup misconfigured: {remote_err}"
        embed.description = "\n".join(
            f"`{f}` — {s:,} bytes — {c}" for f, s, c in rows) + note
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(Backup(bot))
