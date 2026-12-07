"""
Server Tag features — Feature 2: Cross-Server Join Reward.

On join, checks the new member's Discord "server tag" (Member.primary_guild,
added in discord.py 2.6.0) against this guild's configured partner-server
list (dashboard-managed, tag_partner_rewards). A match grants a one-time
reward via the shared reward_engine; tag_join_reward_log makes it one-time
per (guild, partner, user) so a leave-and-rejoin can't farm it.

Deliberately its own cog with its own on_member_join listener, separate
from cogs/welcome.py's — same multi-listener pattern main.py/botprofile.py
already use for on_guild_join. No shared state with cogs/tagmissions.py
(Feature 1) — separate tables, separate listener, per spec.
"""
import discord
from discord.ext import commands
import aiosqlite

from database import DB_PATH
from utils.reward_engine import give_reward, RewardError


class TagPartners(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return

        primary = member.primary_guild
        # discord.py maps the payload's ``identity_guild_id`` to PrimaryGuild.id.
        # The payload key is not exposed as an attribute on the model.
        if not primary or not primary.identity_enabled or not primary.id:
            return

        partner_guild_id = primary.id

        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT reward_type, reward_amount, reward_role_id, welcome_message
                FROM tag_partner_rewards
                WHERE guild_id = ? AND partner_guild_id = ? AND enabled = 1
            """, (member.guild.id, partner_guild_id))
            config_row = await cursor.fetchone()

        if not config_row:
            return

        reward_type, reward_amount, reward_role_id, welcome_message = config_row

        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT 1 FROM tag_join_reward_log
                WHERE guild_id = ? AND partner_guild_id = ? AND user_id = ?
            """, (member.guild.id, partner_guild_id, member.id))
            already_rewarded = await cursor.fetchone()

        if already_rewarded:
            return

        try:
            result = await give_reward(
                self.bot, member.guild.id, member.id,
                reward_type=reward_type,
                amount=reward_amount,
                role_id=reward_role_id,
                reason="Cross-server tag partner reward",
                source="tag_partner",
                # The join-reward log is only written on success, so a refused
                # award would normally be retried on the next join - which for a
                # partner tag may never happen. Keying it makes the XP award
                # durable instead of dependent on a repeat event.
                # Guild + partner guild + member for every one-shot type, so a
                # held role/item reward is paid exactly once too.
                idempotency_key=(
                    f"tag_partner:{member.guild.id}:{partner_guild_id}:"
                    f"{member.id}"),
            )
        except RewardError as e:
            print(f"[TAGPARTNERS] reward config error guild={member.guild.id} "
                  f"partner={partner_guild_id}: {e}")
            return

        # A reward held over an item-name clash (utils.pending_rewards) is
        # owed and will be delivered by its own retry, so it is logged like a
        # granted one: another join must not queue it a second time.
        held = bool(result.get("pending"))
        if not result.get("success") and not held:
            print(f"[TAGPARTNERS] reward failed guild={member.guild.id} "
                  f"user={member.id}: {result.get('error')}")
            return

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT OR IGNORE INTO tag_join_reward_log
                    (guild_id, partner_guild_id, user_id)
                VALUES (?, ?, ?)
            """, (member.guild.id, partner_guild_id, member.id))
            await db.commit()

        if held:
            return      # the welcome text may promise a reward not yet delivered
        dm_text = (
            result["warning"]
            if result.get("keep_unequipped") and result.get("warning")
            else welcome_message
        )
        if dm_text:
            try:
                await member.send(dm_text)
            except discord.Forbidden:
                pass  # DMs closed — reward is already granted regardless


async def setup(bot):
    await bot.add_cog(TagPartners(bot))
