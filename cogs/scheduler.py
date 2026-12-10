import re
import uuid
import json
import discord
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from utils.timezone import CAIRO_TZ
from discord.ext import commands, tasks
from discord import app_commands
import aiosqlite
from database import DB_PATH
from utils.emoji import CHECK_EMOJI
from utils.task_lifecycle import ensure_started, wait_until_client_ready

# FEATURE (dark-fixes pass #2): scheduled_messages had a schema
# (database.py) with zero implementation anywhere. This cog is the
# missing scheduler: a background loop that checks for due messages
# once a minute, sends them, and either disables one-off messages or
# rolls repeating ones forward to their next occurrence.
#
# Stored timestamps remain UTC; human-entered wall-clock times are interpreted as Africa/Cairo.
# Command output reflects Cairo where appropriate to avoid the classic
# "why did my 9am message send at 2am" support ticket.

WHEN_RELATIVE_RE = re.compile(r"^(\d+)\s*([mhd])$", re.IGNORECASE)
REPEAT_TYPES = ("none", "hourly", "daily", "weekly")
# Bound stored/admin-supplied intervals so datetime arithmetic and catch-up
# skipping remain finite. These limits allow roughly ten years of repeats.
MAX_REPEAT_INTERVALS = {"hourly": 87_600, "daily": 3_650, "weekly": 520}
# A worker that died mid-send releases its row for recovery. Live workers keep
# renewing nothing: sends are bounded, and this grace prevents a second process
# from immediately replaying an in-flight Discord request.
SEND_LEASE_SECONDS = 120


def parse_when(when: str) -> datetime | None:
    """
    Accepts either a relative shorthand ("30m", "2h", "3d") or an
    absolute "YYYY-MM-DD HH:MM" string, absolute is interpreted as
    Africa/Cairo wall-clock then converted to UTC for storage.
    Returns None if it can't parse — callers turn that into a user
    facing error rather than guessing.
    """
    when = when.strip()
    m = WHEN_RELATIVE_RE.match(when)
    if m:
        amount, unit = int(m.group(1)), m.group(2).lower()
        delta = {"m": timedelta(minutes=amount),
                 "h": timedelta(hours=amount),
                 "d": timedelta(days=amount)}[unit]
        return datetime.now(timezone.utc) + delta

    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            naive = datetime.strptime(when, fmt)
            # Interpret as Cairo wall time
            cairo_dt = naive.replace(tzinfo=CAIRO_TZ)
            return cairo_dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def compute_next_send(current_send_at: datetime, repeat_type: str,
                       repeat_interval: int) -> datetime | None:
    """
    Rolls a repeating message forward to its next occurrence, strictly
    after "now" — if the bot was offline for a while and a daily
    message's slot passed twice, this skips the missed one(s) instead
    of firing a burst of catch-up sends the moment the bot reconnects.
    """
    if repeat_type not in ("hourly", "daily", "weekly"):
        return None
    try:
        interval = int(repeat_interval or 1)
    except (TypeError, ValueError) as exc:
        raise ValueError("repeat_interval must be an integer") from exc
    maximum = MAX_REPEAT_INTERVALS[repeat_type]
    if isinstance(repeat_interval, bool) or not 1 <= interval <= maximum:
        raise ValueError(
            f"repeat_interval for {repeat_type} must be between 1 and {maximum}")
    step = {"hourly": timedelta(hours=interval),
            "daily": timedelta(days=interval),
            "weekly": timedelta(weeks=interval)}[repeat_type]

    if current_send_at.tzinfo is None:
        current_send_at = current_send_at.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    try:
        next_at = current_send_at + step
        if next_at <= now:
            # Arithmetic skip rather than one loop iteration per missed slot.
            skipped = (now - next_at) // step + 1
            next_at += step * skipped
    except OverflowError as exc:
        raise ValueError("repeat schedule exceeds datetime range") from exc
    return next_at


class Scheduler(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        ensure_started(self.check_scheduled)

    def cog_unload(self):
        self.check_scheduled.cancel()

    @tasks.loop(seconds=60)
    async def check_scheduled(self):
        # One-shot XP awards (missions, minigames, events, tag rewards) that a
        # correction's fence refused stay queued until it is safe to write them.
        # The caller-side drains settle most of them on the member's next
        # activity; this sweep settles the rest, including everything left over
        # when the process last stopped. Never allowed to break scheduling.
        try:
            from utils.level_ops import drain_xp_grants_sweep
            swept = await drain_xp_grants_sweep(bot=self.bot)
            if swept.get("applied"):
                print(f"[SCHEDULER] settled {swept['applied']} queued XP "
                      f"award(s) across {swept['members']} member(s)")
        except Exception as e:
            print(f"[SCHEDULER] queued-XP sweep failed: {e}")

        # Mission / minigame / event rewards the Inventory refused over a name
        # clash wait in pending_rewards; deliver the ones whose name is free
        # now. One indexed SELECT when nothing is waiting.
        try:
            from utils.pending_rewards import retry as retry_pending_rewards
            retried = await retry_pending_rewards(self.bot)
            if retried.get("delivered"):
                print(f"[SCHEDULER] delivered {retried['delivered']} pending "
                      f"reward(s)")
        except Exception as e:
            print(f"[SCHEDULER] pending-reward retry failed: {e}")

        # Streak notices use one bounded, durable outbox sweep rather than
        # one sleeping task per member. DM failures are isolated from claims.
        try:
            from utils.streak_notifications import dispatch_streak_break_notifications
            notices = await dispatch_streak_break_notifications(self.bot)
            if notices.get("sent") or notices.get("blocked") or notices.get("retried"):
                print(f"[SCHEDULER] streak notices: {notices}")
        except Exception as e:
            print(f"[SCHEDULER] streak-notice sweep failed: {e}")

        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id FROM scheduled_messages
                WHERE enabled = 1 AND send_at <= ?
                ORDER BY send_at, id
            """, (now,))
            due_ids = [row[0] for row in await cursor.fetchall()]

        for row_id in due_ids:
            # A lease makes the occurrence unavailable to other workers. It is
            # consumed only after a verified send; definite failures release it,
            # and expired leases are recovered after restart.
            claimed = None
            try:
                claimed = await self._claim_due(row_id)
                if not claimed:
                    continue
                outcome = await self._fire(
                    row_id, claimed["channel_id"], claimed["message_text"],
                    claimed["embed_data"])
                if outcome == "sent":
                    await self._mark_sent(row_id, claimed["claim_token"])
                elif outcome == "failed":
                    await self._restore_after_failure(claimed)
                # Ambiguous outcomes keep the lease. Expiry recovery may replay
                # an occurrence Discord accepted but did not acknowledge; this
                # is the explicit at-least-once recovery tradeoff.
            except Exception as e:
                # One malformed row or transient DB error must never kill the
                # loop for every guild. If a claim was already committed, do
                # not restore blindly: the send outcome may be uncertain.
                print(f"[SCHEDULER] Task {row_id} failed: {e}")

    @staticmethod
    def _lease(raw) -> dict | None:
        try:
            value = json.loads(raw) if raw and str(raw).startswith("{") else None
            return value if isinstance(value, dict) and value.get("state") == "sending" else None
        except (TypeError, ValueError):
            return None

    async def _recover_claim(self, db, row_id: int, raw) -> bool:
        """Finish an expired claim. Return True when the row remains due.

        A crash before Discord accepted the request must not lose the occurrence.
        Recovery advances repeating schedules arithmetically (never a burst) and
        restores one-shot rows. enabled=0 always wins over stale recovery.
        """
        lease = self._lease(raw)
        if not lease:
            return False
        started = datetime.fromisoformat(lease["started_at"])
        if datetime.now(timezone.utc) - started < timedelta(seconds=SEND_LEASE_SECONDS):
            return False
        previous_send_at = lease["previous_send_at"]
        cursor = await db.execute(
            "SELECT repeat_type, repeat_interval FROM scheduled_messages WHERE id=?",
            (row_id,))
        row = await cursor.fetchone()
        next_at = None
        if row and row[0] != "none":
            next_at = compute_next_send(
                datetime.strptime(previous_send_at, "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=timezone.utc), row[0], row[1])
        await db.execute(
            "UPDATE scheduled_messages SET send_at=?, last_sent=?, enabled=1 "
            "WHERE id=? AND enabled=1 AND last_sent=?",
            ((next_at or datetime.strptime(previous_send_at, "%Y-%m-%d %H:%M:%S")
              ).strftime("%Y-%m-%d %H:%M:%S") if next_at else previous_send_at,
             lease.get("previous_last_sent"), row_id, raw))
        return next_at is None

    async def _claim_due(self, row_id: int) -> dict | None:
        """Lease one due occurrence without consuming it before the send."""
        now = datetime.now(timezone.utc)
        async with aiosqlite.connect(DB_PATH, timeout=10) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await db.execute(
                    "SELECT guild_id, channel_id, message_text, embed_data, "
                    "send_at, repeat_type, repeat_interval, last_sent, enabled "
                    "FROM scheduled_messages WHERE id=? AND enabled=1 AND send_at<=?",
                    (row_id, now.strftime("%Y-%m-%d %H:%M:%S")))
                row = await cursor.fetchone()
                if not row:
                    await db.rollback()
                    return None
                (guild_id, channel_id, message_text, embed_data, send_at_str,
                 repeat_type, repeat_interval, last_sent, enabled) = row
                if self._lease(last_sent):
                    await self._recover_claim(db, row_id, last_sent)
                    await db.commit()
                    return None
                try:
                    # Validate before sending a row whose completion could
                    # never be recorded. A poison schedule is disabled.
                    compute_next_send(
                        datetime.strptime(send_at_str, "%Y-%m-%d %H:%M:%S").replace(
                            tzinfo=timezone.utc), repeat_type, repeat_interval)
                except (TypeError, ValueError) as exc:
                    await db.execute(
                        "UPDATE scheduled_messages SET enabled=0, last_sent=? WHERE id=?",
                        (f"invalid schedule: {exc}", row_id))
                    await db.commit()
                    print(f"[SCHEDULER] Disabled invalid task {row_id}: {exc}")
                    return None
                token = uuid.uuid4().hex
                lease = json.dumps({
                    "state": "sending", "token": token,
                    "started_at": now.isoformat(),
                    "previous_send_at": send_at_str,
                    "previous_last_sent": last_sent,
                }, separators=(",", ":"))
                cursor = await db.execute(
                    "UPDATE scheduled_messages SET last_sent=? "
                    "WHERE id=? AND enabled=1 AND send_at<=? AND last_sent IS ?",
                    (lease, row_id, now.strftime("%Y-%m-%d %H:%M:%S"), last_sent))
                if cursor.rowcount != 1:
                    await db.rollback()
                    return None
                await db.commit()
                return {
                    "id": row_id, "guild_id": guild_id, "channel_id": channel_id,
                    "message_text": message_text, "embed_data": embed_data,
                    "send_at": send_at_str, "repeat_type": repeat_type,
                    "repeat_interval": repeat_interval, "claim_token": token,
                    "lease": lease,
                }
            except Exception:
                if db.in_transaction:
                    await db.rollback()
                raise

    async def _mark_sent(self, row_id: int, claim_token: str) -> None:
        """Consume only the occurrence owned by this exact lease."""
        now = datetime.now(timezone.utc)
        async with aiosqlite.connect(DB_PATH, timeout=10) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await db.execute(
                    "SELECT last_sent, send_at, repeat_type, repeat_interval, enabled "
                    "FROM scheduled_messages WHERE id=? AND enabled=1", (row_id,))
                row = await cursor.fetchone()
                lease = self._lease(row[0]) if row else None
                if not lease or lease.get("token") != claim_token:
                    await db.rollback()
                    return
                next_at = compute_next_send(
                    datetime.strptime(row[1], "%Y-%m-%d %H:%M:%S").replace(
                        tzinfo=timezone.utc), row[2], row[3])
                await db.execute(
                    "UPDATE scheduled_messages SET send_at=?, last_sent=?, enabled=? "
                    "WHERE id=? AND enabled=1 AND last_sent=?",
                    ((next_at.strftime("%Y-%m-%d %H:%M:%S") if next_at else row[1]),
                     now.strftime("%Y-%m-%d %H:%M:%S"), 1 if next_at else 0,
                     row_id, row[0]))
                await db.commit()
            except Exception:
                if db.in_transaction:
                    await db.rollback()
                raise

    async def _restore_after_failure(self, claimed: dict) -> None:
        """Restore a definite failure only if its lease still owns the row."""
        async with aiosqlite.connect(DB_PATH, timeout=10) as db:
            lease = self._lease(claimed["lease"])
            cursor = await db.execute(
                "UPDATE scheduled_messages SET send_at=?, last_sent=? "
                "WHERE id=? AND enabled=1 AND last_sent=?",
                (lease["previous_send_at"], lease.get("previous_last_sent"),
                 claimed["id"], claimed["lease"]))
            await db.commit()
            if cursor.rowcount != 1:
                print(f"[SCHEDULER] Could not restore failed task {claimed['id']}; "
                      "it was cancelled or superseded")

    async def _fire(self, row_id: int, channel_id: int,
                     message_text: str | None, embed_data: str | None) -> str:
        try:
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                print(f"[SCHEDULER] Skipped scheduled message {row_id}: "
                      f"channel {channel_id} not found (deleted or bot removed?) — will retry")
                return "failed"
            embed = None
            if embed_data:
                try:
                    embed = discord.Embed.from_dict(json.loads(embed_data))
                except Exception as e:
                    print(f"[SCHEDULER] Bad embed_data for scheduled message {row_id}: {e}")
                    return "failed"
            await channel.send(
                content=message_text or None, embed=embed,
                allowed_mentions=discord.AllowedMentions.none())
            return "sent"
        except (discord.NotFound, discord.Forbidden) as e:
            print(f"[SCHEDULER] Scheduled message {row_id} definitively rejected: {e} — will retry")
            return "failed"
        except Exception as e:
            print(f"[SCHEDULER] Scheduled message {row_id} has an uncertain send outcome: {e} — "
                  "keeping the at-most-once claim to avoid a duplicate")
            return "uncertain"

    @check_scheduled.before_loop
    async def before_check_scheduled(self):
        # Poll is_ready() instead of awaiting wait_until_ready(): this cog is
        # loaded before login(), where wait_until_ready() raises and kills the
        # loop task on arrival (see utils/task_lifecycle.py).
        await wait_until_client_ready(self.bot)

    # ── admin commands ───────────────────────────────────────────────

    @app_commands.command(name="schedule_message",
                          description="Schedule a message to be sent later (Cairo time)")
    @app_commands.describe(
        channel="Where to send it",
        message="The message text",
        when="Relative (\"30m\", \"2h\", \"3d\") or absolute Cairo \"YYYY-MM-DD HH:MM\" (Africa/Cairo)",
        repeat="Repeat this message? Default: no",
        repeat_interval="Repeat every N hours/days/weeks (matches 'repeat'), default 1")
    @app_commands.choices(repeat=[
        app_commands.Choice(name="No — send once", value="none"),
        app_commands.Choice(name="Every N hours", value="hourly"),
        app_commands.Choice(name="Every N days", value="daily"),
        app_commands.Choice(name="Every N weeks", value="weekly"),
    ])
    @app_commands.checks.has_permissions(manage_guild=True)
    async def schedule_message(self, interaction: discord.Interaction,
                               channel: discord.TextChannel, message: str, when: str,
                               repeat: app_commands.Choice[str] = None,
                               repeat_interval: int = 1):
        try:
            send_at = parse_when(when)
        except (OverflowError, ValueError):
            send_at = None
        if send_at is None:
            await interaction.response.send_message(
                "Couldn't parse that time. Use relative shorthand like `30m`, `2h`, `3d`, "
                "or an absolute Cairo time like `2026-07-20 14:00` (Africa/Cairo).", ephemeral=True)
            return

        repeat_type = repeat.value if repeat else "none"
        if repeat_type not in REPEAT_TYPES:
            await interaction.response.send_message("Invalid repeat type.", ephemeral=True)
            return
        if repeat_type == "none":
            repeat_interval = 1
        else:
            maximum = MAX_REPEAT_INTERVALS[repeat_type]
            if (isinstance(repeat_interval, bool)
                    or not isinstance(repeat_interval, int)
                    or not 1 <= repeat_interval <= maximum):
                await interaction.response.send_message(
                    f"Repeat interval for {repeat_type} must be between 1 and {maximum}.",
                    ephemeral=True)
                return

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO scheduled_messages
                    (guild_id, channel_id, message_text, send_at,
                     repeat_type, repeat_interval, created_by)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (interaction.guild.id, channel.id, message,
                  send_at.strftime("%Y-%m-%d %H:%M:%S"),
                  repeat_type, repeat_interval, interaction.user.id))
            await db.commit()

        repeat_note = "" if repeat_type == "none" else \
            f" (repeating every {repeat_interval} {repeat_type.replace('ly', '')}{'s' if repeat_interval != 1 else ''})"
        # Show Cairo time to user, stored as UTC
        cairo_display = send_at.astimezone(CAIRO_TZ).strftime('%Y-%m-%d %H:%M')
        await interaction.response.send_message(
            f"{CHECK_EMOJI} Scheduled for {channel.mention} at "
            f"`{cairo_display} Africa/Cairo`{repeat_note}.", ephemeral=True)

    @app_commands.command(name="schedule_list",
                          description="List this server's scheduled messages")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def schedule_list(self, interaction: discord.Interaction):
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, channel_id, message_text, send_at, repeat_type,
                       repeat_interval, enabled
                FROM scheduled_messages
                WHERE guild_id = ?
                ORDER BY enabled DESC, send_at ASC
                LIMIT 20
            """, (interaction.guild.id,))
            rows = await cursor.fetchall()

        if not rows:
            await interaction.response.send_message(
                "No scheduled messages for this server yet.", ephemeral=True)
            return

        embed = discord.Embed(title="🗓️ Scheduled Messages", color=0x5865F2)
        for row_id, channel_id, text, send_at, rtype, rinterval, enabled in rows:
            channel = interaction.guild.get_channel(channel_id)
            chan_label = channel.mention if channel else f"(deleted channel {channel_id})"
            status = "🟢 active" if enabled else "⚪ done / disabled"
            repeat_label = "one-off" if rtype == "none" else f"every {rinterval} {rtype.replace('ly','')}(s)"
            preview = (text[:60] + "…") if text and len(text) > 60 else (text or "(embed only)")
            # send_at stored as UTC string; display as Cairo
            try:
                _dt = datetime.strptime(send_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(CAIRO_TZ)
                send_display = _dt.strftime("%Y-%m-%d %H:%M Africa/Cairo")
            except Exception:
                send_display = f"{send_at} UTC"
            embed.add_field(
                name=f"#{row_id} — {status}",
                value=f"{chan_label} · `{send_display}` · {repeat_label}\n{preview}",
                inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="schedule_cancel",
                          description="Cancel a scheduled message by ID")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def schedule_cancel(self, interaction: discord.Interaction, message_id: int):
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                UPDATE scheduled_messages SET enabled = 0
                WHERE id = ? AND guild_id = ?
            """, (message_id, interaction.guild.id))
            await db.commit()
            found = cursor.rowcount > 0
        if found:
            await interaction.response.send_message(
                f"Cancelled scheduled message #{message_id}.", ephemeral=True)
        else:
            await interaction.response.send_message(
                f"No scheduled message #{message_id} found for this server.", ephemeral=True)


async def setup(bot):
    await bot.add_cog(Scheduler(bot))
