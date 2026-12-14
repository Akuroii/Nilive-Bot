import discord
from discord.ext import commands
from discord import app_commands
import aiosqlite
from datetime import datetime, timezone
from discord.ext import tasks
from database import DB_PATH
from utils.mvp_engine import (
    MAX_CYCLE_HOURS, MAX_WEIGHT, active_scores, get_config as get_mvp_config,
    pending_activity, record_activity,
)
from utils.emoji import CHECK_EMOJI
from utils.task_lifecycle import ensure_started, wait_until_client_ready


class MVP(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        ensure_started(self.mvp_cycle_task)

    def cog_unload(self):
        self.mvp_cycle_task.cancel()

    # ─── SCORE MESSAGES (Phase 3 / E1: now driven by the Activity
    # Engine's activity_message event instead of its own on_message
    # listener — word_count used to be computed here independently
    # of cogs/leveling.py's identical computation on the same
    # message; now it's computed once, centrally, in
    # cogs/activity_engine.py and passed to both.) ─────────────────
    @commands.Cog.listener()
    async def on_activity_message(self, message: discord.Message,
                                   word_count: int):
        if message.author.bot or not message.guild:
            return
        at = getattr(message, "created_at", None) or datetime.now(timezone.utc)
        async with pending_activity(message.guild.id, at):
            config = await get_mvp_config(message.guild.id)
            if not config["enabled"]:
                return
            await record_activity(
                message.guild.id, message.author.id, now=at,
                message_score=word_count * config["chat_word_weight"],
                cycle_hours=config["cycle_hours"])

    # ─── SCORE VOICE (Phase 3 / E1: now driven by the Activity
    # Engine's activity_voice_tick event instead of MVP's own
    # join/leave session timer.
    #
    # Eligibility, including the guild's voice farming guard, belongs to
    # the Activity Engine. Each dispatched tick counts once. ───────────
    @commands.Cog.listener()
    async def on_activity_voice_tick(self, guild: discord.Guild,
                                      member: discord.Member,
                                      flags: dict):
        try:
            from cogs.activity_engine import voice_tick_at
            at = voice_tick_at.get() or datetime.now(timezone.utc)
            async with pending_activity(guild.id, at):
                config = await get_mvp_config(guild.id)
                if not config["enabled"]:
                    return
                await record_activity(
                    guild.id, member.id, now=at, voice_minutes=1,
                    voice_score=config["voice_minute_weight"],
                    cycle_hours=config["cycle_hours"])
        except Exception as e:
            print(f"[MVP] voice tick error for member {member.id} "
                  f"in guild {guild.id}: {e}")

    # ─── MVP CYCLE TASK ──────────────────────────────────
    @tasks.loop(minutes=5)
    async def mvp_cycle_task(self):
        """Bounded catch-up for populated periods; never replay downtime."""
        from utils.mvp_engine import settle_cycle
        from utils.mvp_roles import reconcile_mvp_role
        for guild in self.bot.guilds:
            settled = None
            try:
                for _ in range(8):
                    settled = await settle_cycle(self.bot, guild)
                    if not settled or not settled["overdue"]:
                        break
            except Exception as e:
                print(f"[MVP CYCLE] Error for guild {guild.id}: {e}")
            # A commit already attempted this. Otherwise retry the latest
            # confirmed award, even after restart or a failed new settlement.
            if not settled:
                try:
                    await reconcile_mvp_role(guild)
                except Exception as e:
                    print(f"[MVP] guild={guild.id} role reconciliation unresolved: {e}")

    @mvp_cycle_task.before_loop
    async def before_mvp_task(self):
        # Poll is_ready() instead of awaiting wait_until_ready(): this cog is
        # loaded before login(), where wait_until_ready() raises and kills the
        # loop task on arrival (see utils/task_lifecycle.py).
        await wait_until_client_ready(self.bot)

    # ─── SLASH COMMANDS ──────────────────────────────────
    @app_commands.command(name="mvp_scores",
                          description="View MVP scores for the active cycle")
    async def mvp_scores(self, interaction: discord.Interaction):
        async with aiosqlite.connect(DB_PATH) as db:
            rows = await active_scores(db, interaction.guild.id, limit=10)

        if not rows:
            await interaction.response.send_message(
                "No scores in the active MVP cycle yet.", ephemeral=True)
            return

        embed = discord.Embed(title="🏆 MVP Scores · Active Cycle",
                              color=0xFFD700)
        medals = ["🥇", "🥈", "🥉"]
        for uid, msg, voice, total, i in rows:
            medal  = medals[i-1] if i <= 3 else f"#{i}"
            member = interaction.guild.get_member(uid)
            name   = member.display_name if member else f"User {uid}"
            embed.add_field(
                name=f"{medal} {name}",
                value=(f"💬 {msg:.1f} pts | "
                       f"🎙️ {voice:.1f} min | "
                       f"**{total:.1f} total**"),
                inline=False)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="mvp_setup",
                          description="Configure MVP system")
    @app_commands.checks.has_permissions(administrator=True)
    async def mvp_setup(self, interaction: discord.Interaction,
                        mvp_role: discord.Role = None,
                        announce_channel: discord.TextChannel = None,
                        cycle_hours: int = None,
                        chat_weight: float = None,
                        voice_weight: float = None):
        # Discord supplies None for every omitted option. Resolve those from
        # the existing config (or the canonical defaults for first setup),
        # so changing one field cannot erase the rest.
        current = await get_mvp_config(interaction.guild.id)
        role_id = mvp_role.id if mvp_role is not None else current["mvp_role_id"]
        channel_id = (announce_channel.id if announce_channel is not None
                      else current["announce_channel_id"])
        resolved_cycle = cycle_hours if cycle_hours is not None else current["cycle_hours"]
        resolved_chat = chat_weight if chat_weight is not None else current["chat_word_weight"]
        resolved_voice = voice_weight if voice_weight is not None else current["voice_minute_weight"]

        if mvp_role is not None:
            from utils.permissions import check_bot_role_position
            valid, warning = check_bot_role_position(interaction.guild, mvp_role)
            if not valid:
                return await interaction.response.send_message(warning, ephemeral=True)
        if not 1 <= resolved_cycle <= MAX_CYCLE_HOURS:
            return await interaction.response.send_message(
                f"Cycle length must be between 1 and {MAX_CYCLE_HOURS} hours.", ephemeral=True)
        if not (0 <= resolved_chat <= MAX_WEIGHT and 0 <= resolved_voice <= MAX_WEIGHT):
            return await interaction.response.send_message(
                f"Weights must be between 0 and {MAX_WEIGHT:,}.", ephemeral=True)
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO mvp_config
                    (guild_id, mvp_role_id, announce_channel_id,
                     cycle_hours, chat_word_weight,
                     voice_minute_weight, enabled)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(guild_id) DO UPDATE SET
                    mvp_role_id         = excluded.mvp_role_id,
                    announce_channel_id = excluded.announce_channel_id,
                    cycle_hours         = excluded.cycle_hours,
                    chat_word_weight    = excluded.chat_word_weight,
                    voice_minute_weight = excluded.voice_minute_weight
            """, (interaction.guild.id, role_id, channel_id,
                  resolved_cycle, resolved_chat, resolved_voice))
            await db.commit()

        embed = discord.Embed(title="MVP System Configured",
                              color=0x57F287)
        embed.add_field(name="Cycle", value=f"Every {resolved_cycle}h")
        embed.add_field(name="Chat Weight", value=f"{resolved_chat}x")
        embed.add_field(name="Voice Weight", value=f"{resolved_voice}x")
        if role_id is not None:
            embed.add_field(name="MVP Role", value=f"<@&{role_id}>")
        if channel_id is not None:
            embed.add_field(name="Announce", value=f"<#{channel_id}>")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="mvp_force",
                          description="Force a new MVP cycle now (admin)")
    @app_commands.checks.has_permissions(administrator=True)
    async def mvp_force(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        from utils.mvp_engine import settle_cycle
        try:
            settled = await settle_cycle(self.bot, interaction.guild, force=True)
        except Exception as exc:
            print(f"[MVP] force failed guild={interaction.guild.id}: {type(exc).__name__}: {exc}")
            await interaction.followup.send("Could not confirm settlement. Check MVP history and the bot log.")
            return
        if not settled:
            await interaction.followup.send("No cycle was closed. Check MVP settings or retry.")
            return
        if not settled["winners"]:
            await interaction.followup.send("No eligible winners this cycle.")
            return
        names = ", ".join(f"{w['rank']}- <@{w['user_id']}>" for w in settled["winners"])
        await interaction.followup.send(f"{CHECK_EMOJI} Forced MVP cycle: {names}")


async def setup(bot):
    await bot.add_cog(MVP(bot))
