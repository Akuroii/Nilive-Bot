import discord
from discord.ext import commands, tasks
from discord import app_commands
import aiosqlite
import asyncio
import json
import random
from datetime import datetime, timezone, timedelta
from database import DB_PATH
from utils.formatters import snapshot_user, now_iso
from utils.level_ops import enqueue_xp_grant, xp_amount_or_none
from utils.currency import get_currency_config, currency_amount
from utils.emoji import CHECK_EMOJI
from utils.task_lifecycle import ensure_started, wait_until_client_ready


async def give_reward(bot: discord.Client,
                       guild: discord.Guild,
                       member: discord.Member,
                       reward_type: str,
                       reward_value: str,
                       duration_hours: int = None,
                       idempotency_key: str | None = None):
    """
    Awards an event reward to a member.
    reward_type: 'coins', 'diamonds', 'xp', 'role', 'temp_role', 'item'

    `idempotency_key` makes a refused award durable instead of lost. The winner
    row in `event_winners` is committed BEFORE this runs, so the member cannot
    claim twice and a grant the correction fence refused would never be retried
    - the reward would simply vanish. See utils/reward_engine.give_reward().

    Phase 3 / E2: this used to duplicate the exact same coin/xp/role/
    temp_role granting logic that also lived in cogs/shop.py and
    cogs/leveling.py, each with its own small differences (this one,
    for instance, never actually checked add_roles() for failure
    beyond a bare except-pass, and its XP grant didn't do level-up
    detection at all — a member could hit a new level from an event
    reward and never get their level-up rewards or announcement).
    Now a thin wrapper around utils.reward_engine.give_reward(), the
    one place all of that logic lives.

    Phase 3 / E4 CLOSEOUT: 'item' rewards now route through the same
    engine call into utils/inventory.py — reward_value is used as the
    item_name and duration_hours is ignored for items (they don't
    expire). This mirrors how cogs/shop.py's "Custom" item type
    already delivers into Inventory instead of a no-op.
    """
    from utils.reward_engine import give_reward as _engine_give_reward

    if reward_type == "item":
        result = await _engine_give_reward(
            bot, guild.id, member.id, "item",
            amount=1, item_name=reward_value, item_type="event_drop",
            reason=f"Event reward: {reward_value}",
            source="event",
            # The item branch used to drop the key, so a held item reward could
            # not be matched to this win. Every one-shot type carries it.
            idempotency_key=idempotency_key,
        )
    else:
        result = await _engine_give_reward(
            bot, guild.id, member.id, reward_type,
            amount=reward_value if reward_type in ("coins", "diamonds", "xp") else None,
            role_id=reward_value if reward_type in ("role", "temp_role") else None,
            duration_hours=duration_hours,
            reason="Event reward",
            source="event",
            idempotency_key=idempotency_key,
        )
    if not result.get("success"):
        print(f"[EVENTS] Reward grant failed: {result.get('error')}")
    return result


class ButtonRaceView(discord.ui.View):
    """First N users to click win."""

    def __init__(self, event_id: int, max_winners: int,
                 reward_type: str, reward_value: str,
                 reward_duration: int = None):
        super().__init__(timeout=300)
        self.event_id        = event_id
        self.max_winners     = max_winners
        self.reward_type     = reward_type
        self.reward_value    = reward_value
        self.reward_duration = reward_duration
        self.winners:  list[int] = []
        self.winner_count: int = 0
        self.finished: bool      = False

    async def _finish_if_full(self, interaction) -> None:
        """Preserve first-N winner semantics regardless of delivery outcome."""
        if self.winner_count < self.max_winners:
            return
        self.finished = True
        for item in self.children:
            item.disabled = True
        await interaction.message.edit(view=self)
        await interaction.channel.send(
            "🏁 Event ended. All winners have claimed their rewards.")

    @discord.ui.button(label="🏁 Claim Reward",
                       style=discord.ButtonStyle.green,
                       custom_id="event_claim")
    async def claim(self, interaction: discord.Interaction,
                    button: discord.ui.Button):
        if self.finished:
            await interaction.response.send_message(
                "This event has ended.", ephemeral=True)
            return
        if interaction.user.id in self.winners:
            await interaction.response.send_message(
                "You already claimed this reward.",
                ephemeral=True)
            return

        snap = snapshot_user(interaction.user)
        reward_debt_id = None

        # An unusable value is not queued; give_reward still reports it below.
        xp_amount = (xp_amount_or_none(self.reward_value)
                     if self.reward_type == "xp" else None)

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                # The write lock makes the duplicate check, capacity check and
                # insert one atomic decision across every View instance/process.
                cursor = await db.execute("""
                    SELECT 1 FROM event_winners
                    WHERE event_id = ? AND guild_id = ? AND user_id = ?
                """, (self.event_id, interaction.guild.id, interaction.user.id))
                if await cursor.fetchone():
                    await db.execute("ROLLBACK")
                    await interaction.response.send_message(
                        "You already claimed this reward.", ephemeral=True)
                    return
                cursor = await db.execute("""
                    SELECT COUNT(*) FROM event_winners
                    WHERE event_id = ? AND guild_id = ?
                """, (self.event_id, interaction.guild.id))
                self.winner_count = int((await cursor.fetchone())[0])
                if self.winner_count >= self.max_winners:
                    await db.execute("ROLLBACK")
                    self.finished = True
                    await interaction.response.send_message(
                        "This event has ended.", ephemeral=True)
                    return
                await db.execute("""
                    INSERT INTO event_winners
                        (event_id, guild_id, user_id,
                         user_display_name)
                    VALUES (?, ?, ?, ?)
                """, (self.event_id, interaction.guild.id,
                      interaction.user.id,
                      snap["display_name"]))
                if xp_amount is not None:
                    # Queue the award in the SAME transaction that records the
                    # winner so a crash cannot leave an unpayable winner row.
                    await enqueue_xp_grant(
                        interaction.guild.id, interaction.user.id, xp_amount,
                        idem_key=(f"event:{interaction.guild.id}:"
                                  f"{self.event_id}:{interaction.user.id}"),
                        source="event", reason="Event reward", db=db)
                # Non-XP delivery has no durable XP queue. Persist the exact
                # engine request with the winner BEFORE committing so a crash
                # between claiming and delivery leaves a retryable debt.
                if self.reward_type != "xp":
                    from utils.pending_rewards import park
                    reward_key = (f"event:{interaction.guild.id}:"
                                  f"{self.event_id}:{interaction.user.id}")
                    payload = {
                        "amount": self.reward_value if self.reward_type in (
                            "coins", "diamonds") else (1 if self.reward_type == "item" else None),
                        "role_id": self.reward_value if self.reward_type in (
                            "role", "temp_role") else None,
                        "duration_hours": self.reward_duration,
                        "item_name": self.reward_value if self.reward_type == "item" else None,
                        "item_type": "event_drop",
                        "reason": (f"Event reward: {self.reward_value}"
                                   if self.reward_type == "item" else "Event reward"),
                        "source": "event",
                        "idempotency_key": reward_key,
                    }
                    reward_debt_id = await park(
                        interaction.guild.id, interaction.user.id, self.reward_type,
                        payload, source="event",
                        reason=f"Event {self.event_id} winner reward",
                        error="Awaiting delivery", db=db, attempts=0)
                self.winner_count += 1
                await db.commit()
            except Exception:
                if db.in_transaction:
                    await db.execute("ROLLBACK")
                raise

        self.winners.append(interaction.user.id)

        if self.reward_type != "xp":
            # Claim the durable debt, deliver it once, and settle the same row.
            # A restart leaves pending/delivering recovery instead of a lost win.
            from utils.pending_rewards import retry as retry_pending
            retry_outcome = await retry_pending(
                interaction.client, interaction.guild.id, interaction.user.id,
                limit=100, row_id=reward_debt_id, details=True)
            # Preserve engine warnings (including a granted-but-unequipped
            # item) instead of flattening every delivered debt to success.
            detail = next((d for d in retry_outcome.get("details", [])
                           if d["row_id"] == reward_debt_id), None)
            if detail is not None:
                result = detail["result"]
            else:
                # A concurrent retry may own the row. Never pay again here;
                # report the durable state and let the normal sweep continue.
                async with aiosqlite.connect(DB_PATH) as reward_db:
                    from utils.pending_rewards import STATUS_DELIVERED
                    cursor = await reward_db.execute(
                        "SELECT status, last_error FROM pending_rewards WHERE id=? "
                        "AND guild_id=? AND user_id=?",
                        (reward_debt_id, interaction.guild.id, interaction.user.id))
                    delivered = await cursor.fetchone()
                if delivered and delivered[0] == STATUS_DELIVERED:
                    result = {"success": True}
                elif delivered and delivered[0] == "needs_review":
                    result = {"success": False,
                              "error": delivered[1] or "Delivery needs review"}
                else:
                    result = {"success": False, "pending": True,
                              "error": delivered[1] if delivered else "Reward pending"}
        else:
            result = await give_reward(
                interaction.client,
                interaction.guild,
                interaction.user,
                self.reward_type,
                self.reward_value,
                self.reward_duration,
            # The winner row above is already COMMITTED, so a second claim is
            # refused with "You already claimed this reward" and a grant the
            # correction fence refused would never be retried. Keying it makes
            # the award durable instead of lost.
            # Keyed for EVERY one-shot type, not just XP: the key is the
            # winner's identity for this event, so a held role/item reward is
            # one debt however often the claim path replays.
            idempotency_key=(f"event:{interaction.guild.id}:{self.event_id}:"
                             f"{interaction.user.id}"))

        if result.get("pending"):
            # Kept, not lost: utils.pending_rewards delivers it on a retry.
            if result.get("name_conflict"):
                msg = ("You won! Your reward is being held because you already own a "
                       "different item with the same name. It arrives by itself once "
                       "that item is used up — see `/inventory`.")
            else:
                msg = ("You won! Your reward is saved and will be delivered "
                       "automatically shortly. If it does not arrive, contact a moderator.")
            await interaction.response.send_message(msg, ephemeral=True)
            await self._finish_if_full(interaction)
            return
        if not result.get("success"):
            await interaction.response.send_message(
                "You won, but the reward could not be delivered. Please contact a moderator.",
                ephemeral=True)
            await self._finish_if_full(interaction)
            return

        cur = await get_currency_config(interaction.guild.id)
        cc, cd = cur["coins"], cur["diamonds"]
        if self.reward_type == "coins":
            reward_str = (f"**{int(self.reward_value):,}** "
                          f"{cc['emoji']} {cc['name']}")
        elif self.reward_type == "diamonds":
            reward_str = f"**{int(self.reward_value):,}** {cd['emoji']} {cd['name']}"
        elif self.reward_type == "xp":
            reward_str = f"**{int(self.reward_value):,}** XP"
        elif self.reward_type == "item":
            reward_str = f"**{self.reward_value}**"
        else:
            reward_str = "your reward"

        message = f"🎉 You won {reward_str} ({self.winner_count}/{self.max_winners})"
        if result.get("keep_unequipped") and result.get("warning"):
            message += f"\n\n{result['warning']}"
        await interaction.response.send_message(message, ephemeral=True)

        await self._finish_if_full(interaction)


class Events(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        ensure_started(self.scheduled_events_task)

    def cog_unload(self):
        self.scheduled_events_task.cancel()

    @tasks.loop(minutes=15)
    async def scheduled_events_task(self):
        """
        Fires scheduled events at the right time.

        PHASE 2 FIX: the per-event body (guild/channel lookup,
        _launch_event, then the UPDATE that disables the event) had
        no try/except of its own. _launch_event() already guards its
        own internals, but a bad row, a transient DB error on the
        "disable after firing" UPDATE, or literally any other
        unexpected exception here would propagate up through
        tasks.loop and stop the whole 15-minute loop from ever
        rescheduling — silently killing scheduled events for every
        guild until the bot restarts, same class of bug already fixed
        in cogs/leveling.py's voice_xp_task. Each event is now
        isolated so one bad row can't take the rest down with it.
        """
        now = datetime.now(timezone.utc).isoformat()
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, guild_id, title, description,
                       type, reward_type, reward_value,
                       reward_duration_hours, max_winners,
                       channel_id, embed_data,
                       schedule_type, schedule_time,
                       random_min_hours, random_max_hours
                FROM events
                WHERE enabled = 1
                  AND schedule_type = 'scheduled'
                  AND schedule_time <= ?
            """, (now,))
            due = await cursor.fetchall()

        for ev in due:
            try:
                (eid, guild_id, title, desc, etype,
                 reward_type, reward_value, reward_dur,
                 max_winners, channel_id, embed_data_str,
                 stype, stime, rmin, rmax) = ev

                guild = self.bot.get_guild(guild_id)
                if not guild:
                    continue
                channel = guild.get_channel(int(channel_id)) \
                    if channel_id else None
                if not channel:
                    continue

                launched = await self._launch_event(
                    guild_id, channel, eid, title, desc,
                    reward_type, reward_value,
                    reward_dur, max_winners, embed_data_str)
                if not launched:
                    # Keep the schedule due for retry; a swallowed launch error
                    # must never be recorded as a successfully fired event.
                    continue

                # Disable only after Discord accepted the launch.
                async with aiosqlite.connect(DB_PATH) as db:
                    await db.execute("""
                        UPDATE events SET enabled = 0
                        WHERE id = ?
                    """, (eid,))
                    await db.commit()
            except Exception as e:
                print(f"[EVENTS] scheduled_events_task error for "
                      f"event {ev[0] if ev else '?'}: {e}")

    async def _launch_event(self, guild_id, channel, event_id, title,
                             desc, reward_type, reward_value,
                             reward_dur, max_winners,
                             embed_data_str):
        # guild_id is an explicit parameter. The reward-embed branch below
        # used to read `interaction.guild.id` — but this method has no
        # `interaction` (it is called from both the scheduled-events task
        # and /event_create), so every coin/diamond event raised NameError
        # and was swallowed by the except below: the event silently never
        # posted. Passing the guild through removes the reference entirely.
        # See CURRENCY_AUDIT.md C5.
        try:
            color_int = 0x7c5cbf
            if embed_data_str:
                try:
                    ed        = json.loads(embed_data_str)
                    color_int = int(
                        ed.get("color", "#7c5cbf").strip("#"),
                        16)
                except Exception:
                    pass

            embed = discord.Embed(
                title=f"🎯 {title}",
                description=desc or "Click the button to win.",
                color=color_int)
            embed.add_field(name="Winners", value=str(max_winners))

            cur = None
            if reward_type in ("coins", "diamonds"):
                cur = await get_currency_config(guild_id)
            if reward_type == "coins":
                cc = cur["coins"]
                embed.add_field(name="Reward",
                                value=f"{cc['emoji']} {int(reward_value):,} {cc['name']}")
            elif reward_type == "diamonds":
                cd = cur["diamonds"]
                embed.add_field(name="Reward",
                                value=f"{cd['emoji']} {int(reward_value):,} {cd['name']}")
            elif reward_type == "xp":
                embed.add_field(name="Reward",
                                value=f"⭐ {int(reward_value):,} XP")
            elif reward_type == "item":
                embed.add_field(name="Reward",
                                value=f"🎁 {reward_value} (item)")
            else:
                embed.add_field(name="Reward",
                                value=f"🎁 {reward_value}")

            view = ButtonRaceView(
                event_id=event_id,
                max_winners=max_winners,
                reward_type=reward_type,
                reward_value=reward_value,
                reward_duration=reward_dur)

            await channel.send(embed=embed, view=view)
            return True

        except Exception as e:
            print(f"[EVENTS] Launch error: {e}")
            return False

    @scheduled_events_task.before_loop
    async def before_task(self):
        # Poll is_ready() instead of awaiting wait_until_ready(): this cog is
        # loaded before login(), where wait_until_ready() raises and kills the
        # loop task on arrival (see utils/task_lifecycle.py).
        await wait_until_client_ready(self.bot)

    @app_commands.command(name="event_create",
                          description="Create and launch a button race event")
    @app_commands.checks.has_permissions(administrator=True)
    async def event_create(
            self, interaction: discord.Interaction,
            title: str,
            reward_type: str,
            reward_value: str,
            max_winners: int = 3,
            description: str = "Click the button to win.",
            channel: discord.TextChannel = None,
            duration_hours: int = None):
        target = channel or interaction.channel
        if max_winners < 1:
            await interaction.response.send_message(
                "max_winners must be at least 1.", ephemeral=True)
            return

        # Phase 3 / E4 CLOSEOUT: 'item' added as a valid reward_type —
        # it delivers into the winner's Inventory (utils/inventory.py)
        # via the Reward Engine instead of only ever supporting
        # coins/diamonds/xp/role/temp_role. For 'item', reward_value
        # is the item name (e.g. "Golden Ticket"), not a numeric ID.
        valid_types = ["coins", "diamonds", "xp", "role", "temp_role", "item"]
        if reward_type not in valid_types:
            await interaction.response.send_message(
                f"reward_type must be one of: "
                f"{', '.join(valid_types)}",
                ephemeral=True)
            return

        if reward_type == "item":
            # The item lands in the winner's Inventory under this name, so it
            # must not share it with a potion, title or role item.
            from utils.item_identity import find_name_conflict, KIND_PLAIN
            conflict = await find_name_conflict(
                interaction.guild.id, reward_value, KIND_PLAIN)
            if conflict:
                await interaction.response.send_message(conflict, ephemeral=True)
                return

        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                INSERT INTO events
                    (guild_id, title, description, type,
                     reward_type, reward_value,
                     reward_duration_hours, max_winners,
                     channel_id, enabled)
                VALUES (?, ?, ?, 'button_race', ?, ?, ?, ?, ?, 1)
            """, (
                interaction.guild.id, title, description,
                reward_type, reward_value,
                duration_hours, max_winners,
                target.id,
            ))
            await db.commit()
            event_id = cursor.lastrowid

        launched = await self._launch_event(
            interaction.guild.id, target, event_id, title, description,
            reward_type, reward_value,
            duration_hours, max_winners, None)
        if not launched:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("UPDATE events SET enabled=0 WHERE id=?", (event_id,))
                await db.commit()
            await interaction.response.send_message(
                "Event could not be launched. Please check channel permissions and try again.",
                ephemeral=True)
            return

        await interaction.response.send_message(
            f"Event launched in {target.mention}.",
            ephemeral=True)

    @app_commands.command(name="event_list",
                          description="List recent events")
    @app_commands.checks.has_permissions(administrator=True)
    async def event_list(self, interaction: discord.Interaction):
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, title, reward_type, reward_value,
                       max_winners, enabled, created_at
                FROM events
                WHERE guild_id = ?
                ORDER BY created_at DESC LIMIT 10
            """, (interaction.guild.id,))
            rows = await cursor.fetchall()

        if not rows:
            await interaction.response.send_message(
                "No events yet.", ephemeral=True)
            return

        embed = discord.Embed(title="🎯 Events", color=0x7c5cbf)
        for (eid, title, rtype, rval,
             winners, enabled, ts) in rows:
            status = f"{CHECK_EMOJI} Active" if enabled else "⚫ Ended"
            embed.add_field(
                name=f"#{eid} — {title}",
                value=(f"{status} | {rtype}: {rval} | "
                       f"Max {winners} winners | "
                       f"{str(ts)[:10] if ts else '?'}"),
                inline=False)
        await interaction.response.send_message(
            embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(Events(bot))
