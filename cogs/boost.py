import discord
from discord.ext import commands, tasks
from discord import app_commands
import aiosqlite
from database import DB_PATH
from datetime import datetime, timezone
from utils.permissions import check_bot_role_position
from utils.formatters import now_iso
from utils.emoji import CHECK_EMOJI
from utils.task_lifecycle import ensure_started, wait_until_client_ready
from utils.boost_ledger import (
    advance_scan_cursor_on_live_message,
    clear_member_boost_session,
    evaluate_bot_guild_boost_collection_health,
    is_boost_system_message,
    normalize_premium_since,
    record_boost_system_message,
    resolve_effective_booster_level,
    scan_guild_boost_history,
    summarize_guild_boosters_verification,
)


async def get_boost_config(guild_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT * FROM boost_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        if row:
            cols = [d[0] for d in cursor.description]
            return dict(zip(cols, row))
    return {}


def _booster_level(member: discord.Member) -> int:
    """How many boosts this MEMBER is contributing, as far as Discord exposes it.

    API LIMITATION (launch fix): ``discord.Member`` does NOT expose a per-member
    boost count. It exposes only ``premium_since`` (whether/when this member
    started boosting). ``premium_subscription_count`` is a ``discord.Guild``
    attribute -- the whole server's total -- and must never be read as one
    member's contribution.

    The previous version did ``getattr(member, "premium_subscription_count", 1)``
    on a real Member, so it always fell through to the default and returned
    either 0 or 1. Result: every live booster was level 1 forever, and any
    ``requires_boost_level >= 2`` colour role was permanently unreachable.

    This delegates to utils/timed_ownership._booster_level_for(), which already
    documents and handles exactly this distinction (including test doubles that
    do carry a per-member count), so there is one implementation instead of two
    that disagree. Returns 0 when the member is not boosting.

    Consequence to be explicit about: with a real Member this returns 1, never
    more, so ``requires_boost_level >= 2`` cannot be satisfied from Discord's
    data. That is reported to the admin at configuration time (see
    boostcolor_add) rather than silently granting a tier we cannot verify.
    """
    from utils.timed_ownership import _booster_level_for
    level, _known = _booster_level_for(member)
    return int(level)


async def get_boost_color_roles(guild_id: int) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("""
            SELECT id, role_id, role_name, requires_boost_level
            FROM boost_color_roles WHERE guild_id = ? ORDER BY requires_boost_level ASC
        """, (guild_id,))
        rows = await cursor.fetchall()
    return [{"id": r[0], "role_id": r[1], "role_name": r[2],
              "requires_boost_level": r[3]} for r in rows]


class Boost(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        if callable(getattr(bot, "is_ready", None)):
            ensure_started(self.boost_ledger_scan_loop)

    def cog_unload(self):
        self.boost_ledger_scan_loop.cancel()

    @tasks.loop(seconds=45)
    async def boost_ledger_scan_loop(self):
        """Resumable bounded scan of Discord boost system messages per guild."""
        for guild in list(getattr(self.bot, "guilds", None) or ()):
            try:
                await self.reconcile_guild_boost_ledger(guild)
            except Exception as exc:
                print(f"[BOOST] Ledger scan failed for guild={getattr(guild, 'id', '?')}: {exc}")

    @boost_ledger_scan_loop.before_loop
    async def _before_boost_ledger_scan_loop(self):
        if not callable(getattr(self.bot, "is_ready", None)):
            return
        await wait_until_client_ready(self.bot)

    async def reconcile_guild_boost_ledger(self, guild) -> dict:
        """Run one bounded history scan batch for `guild` and grant configured
        booster reward roles where positive current-session evidence exists.
        """
        scan_result = await scan_guild_boost_history(guild)
        config = await get_boost_config(guild.id)
        if not config or not config.get("enabled", 1):
            return scan_result

        boost1_id = config.get("boost1_role_id")
        boost2_id = config.get("boost2_role_id")

        # Ensure any active booster whose history confirmed >=2 boosts in their
        # current continuous boost session receives boost1 + boost2 (and any
        # active booster missing boost1 receives boost1).
        for member in list(getattr(guild, "members", None) or ()):
            if not getattr(member, "premium_since", None):
                continue
            if boost1_id:
                await self._give_role(guild, member, boost1_id)
            if boost2_id:
                eff_level, confirmed = await resolve_effective_booster_level(
                    guild.id, member.id, member=member
                )
                if confirmed and eff_level >= 2:
                    await self._give_role(guild, member, boost2_id)

        summary = await summarize_guild_boosters_verification(guild)
        scan_result["booster_summary"] = summary
        return scan_result

    async def _reconcile_prestige(self, member):
        from utils.prestige import sync_prestige_roles, handle_vi_full_unboost
        # Core VI expiry is independent of optional boost/reaction/color roles.
        try:
            await handle_vi_full_unboost(self.bot, member.guild, member)
        except Exception as e:
            print(f"[BOOST] VI unboost handling failed: {e}")
        # Sync performs its own locked, authoritative full-unboost check. It no
        # longer consumes effective_tier. Do not call the cache-based getter here:
        # it could undo the live verification above by deleting a valid activation
        # using the original event snapshot / stale guild cache (REST does not
        # update that cache). Failed live verification must also preserve state.
        await sync_prestige_roles(self.bot, member.guild, member)

    @commands.Cog.listener()
    async def on_ready(self):
        if callable(getattr(self.bot, "is_ready", None)):
            ensure_started(self.boost_ledger_scan_loop)
        from utils.prestige import _resolve_member, expire_vi_activation
        async with aiosqlite.connect(DB_PATH) as db:
            pairs = set(await (await db.execute(
                "SELECT guild_id,user_id FROM prestige_vi_activations")).fetchall())
            roles = await (await db.execute(
                "SELECT guild_id,role_id FROM prestige_roles WHERE tier=6")).fetchall()
        # Also retry stale cosmetic roles even if core activation was already deleted.
        for guild_id, role_id in roles:
            guild = self.bot.get_guild(guild_id)
            role = guild.get_role(role_id) if guild else None
            for member in getattr(role, "members", ()):
                pairs.add((guild_id, member.id))
        for guild_id, user_id in pairs:
            try:
                observed_at = datetime.now(timezone.utc)
                try:
                    member = await _resolve_member(self.bot, guild_id, user_id, raise_not_found=True)
                except discord.NotFound:
                    await expire_vi_activation(guild_id, user_id, before=observed_at)
                    continue
                if member is not None:
                    await self._reconcile_prestige(member)
            except Exception as exc:
                print(f"[BOOST] VI reconnect reconciliation failed: {exc}")

        for guild in list(getattr(self.bot, "guilds", None) or ()):
            try:
                res = await self.reconcile_guild_boost_ledger(guild)
                b_sum = res.get("booster_summary") or {}
                if b_sum.get("unknown_history_user_ids"):
                    print(
                        f"[BOOST] guild={guild.id}: {len(b_sum['unknown_history_user_ids'])} "
                        f"active booster(s) have no verifiable boost system message in "
                        f"accessible history (count marked unknown; Level 2 not guessed): "
                        f"{b_sum['unknown_history_user_ids'][:20]}"
                    )
            except Exception as exc:
                print(f"[BOOST] Startup boost ledger reconciliation failed for guild={getattr(guild, 'id', '?')}: {exc}")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Observe Discord boost system messages (`MessageType` 8..11) and
        idempotently record positive boost events in `member_boost_events`.
        """
        guild = getattr(message, "guild", None)
        if guild is None or not is_boost_system_message(message):
            return

        author = getattr(message, "author", None)
        if author is None or getattr(author, "id", None) is None:
            return

        res = await record_boost_system_message(guild, message)
        channel_obj = getattr(message, "channel", None)
        if channel_obj is not None and getattr(channel_obj, "id", None) is not None:
            try:
                await advance_scan_cursor_on_live_message(
                    int(guild.id), int(channel_obj.id), int(message.id)
                )
            except Exception:
                pass

        if not res.get("session_premium_since"):
            return

        config = await get_boost_config(guild.id)
        if not config or not config.get("enabled", 1):
            return

        member = guild.get_member(int(res["user_id"])) or author
        if not getattr(member, "premium_since", None):
            return

        boost1_id = config.get("boost1_role_id")
        boost2_id = config.get("boost2_role_id")
        if boost1_id:
            await self._give_role(guild, member, boost1_id)
        if boost2_id and int(res.get("session_count") or 0) >= 2:
            await self._give_role(guild, member, boost2_id)

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild):
        """Immediately rescan/update scan state if System Channel or boost flags change."""
        before_ch = getattr(before, "system_channel_id", None)
        after_ch = getattr(after, "system_channel_id", None)
        before_flags = getattr(getattr(before, "system_channel_flags", None), "value", None)
        after_flags = getattr(getattr(after, "system_channel_flags", None), "value", None)
        if before_ch != after_ch or before_flags != after_flags:
            try:
                await self.reconcile_guild_boost_ledger(after)
            except Exception as exc:
                print(f"[BOOST LEDGER] on_guild_update reconciliation error in {after.id}: {exc}")

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        from utils.prestige import expire_vi_activation, _resolve_member
        observed_at = datetime.now(timezone.utc)
        # A queued departure may predate a rejoin/activation, even with an
        # empty cache. Confirm absence via fetch; failure is not evidence.
        try:
            current = await _resolve_member(
                self.bot, member.guild.id, member.id, raise_not_found=True)
        except discord.NotFound:
            await expire_vi_activation(member.guild.id, member.id, before=observed_at)
            await clear_member_boost_session(member.guild.id, member.id)
            return
        if current is not None:
            await self._reconcile_prestige(current)
            if not getattr(current, "premium_since", None):
                await clear_member_boost_session(member.guild.id, member.id)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        guild  = after.guild
        if before.premium_since != after.premium_since:
            current = guild.get_member(after.id) or after
            await self._reconcile_prestige(current)
            if before.premium_since and not after.premium_since:
                # Clear prior boost session ledger even when boost_config is
                # disabled or unconfigured so stale events never carry into a
                # future continuous boost session.
                live_check = guild.get_member(after.id) or after
                if not getattr(live_check, "premium_since", None):
                    await clear_member_boost_session(guild.id, after.id)
            elif not before.premium_since and after.premium_since:
                norm_now = normalize_premium_since(after.premium_since)
                if norm_now:
                    await clear_member_boost_session(
                        guild.id, after.id, keep_session_premium_since=norm_now
                    )
        config = await get_boost_config(guild.id)
        if not config or not config.get("enabled", 1):
            return

        before_boosts = before.premium_since
        after_boosts  = after.premium_since

        boost1_id  = config.get("boost1_role_id")
        boost2_id  = config.get("boost2_role_id")
        channel_id = config.get("boost2_channel_id")

        if not before_boosts and after_boosts:
            await self._handle_new_boost(guild, after, boost1_id, boost2_id, channel_id, config)
        elif before_boosts and not after_boosts:
            await self._handle_unboost(guild, after, boost1_id, boost2_id, config)
        elif before_boosts and after_boosts:
            # Check explicit per-member wrapper transitions first (for test
            # doubles), plus ledger-backed >=2 session evidence if `on_message`
            # landed before `on_member_update`. Note: on live Discord, a partial
            # 2 -> 1 downgrade emits no Member attribute change and no system
            # message, so Level 2 is preserved until full unboost (`premium_since -> None`).
            before_level = _booster_level(before)
            after_wrapper_level = _booster_level(after)
            eff_after_level, eff_confirmed = await resolve_effective_booster_level(
                guild.id, after.id, member=after
            )
            if after_wrapper_level > before_level and after_wrapper_level >= 2:
                await self._give_role(guild, after, boost2_id)
            elif eff_confirmed and eff_after_level >= 2 and boost2_id:
                await self._give_role(guild, after, boost2_id)
            elif after_wrapper_level < before_level and after_wrapper_level < 2:
                if config.get("auto_remove_on_unboost", 1):
                    if boost2_id:
                        await Boost._retire_level_dropped_booster_role(
                            guild, after, guild.get_role(int(boost2_id)),
                            "2nd-boost role", required_level=2, log_failure=True)
                    color_roles = await get_boost_color_roles(guild.id)
                    for cr in color_roles:
                        if int(cr.get("requires_boost_level") or 1) > after_wrapper_level:
                            await Boost._retire_level_dropped_booster_role(
                                guild, after, guild.get_role(cr["role_id"]),
                                "colour role",
                                required_level=int(cr["requires_boost_level"]),
                                log_failure=True)
            else:
                print(f"[BOOST] guild={guild.id} user={after.id}: already boosting; "
                      f"no confirmed 2-boost session evidence on member update.")

    async def _handle_new_boost(self, guild, member, boost1_id, boost2_id, channel_id, config):
        norm_now = normalize_premium_since(getattr(member, "premium_since", None))
        if norm_now:
            await clear_member_boost_session(
                guild.id, member.id, keep_session_premium_since=norm_now
            )
        await self._give_role(guild, member, boost1_id)

        # Grant the 2nd-boost role ONLY when positive evidence confirms >= 2
        # boosts in the current continuous `premium_since` session (either via
        # `member_boost_events` if the boost system message arrived first, or
        # an explicit per-member test wrapper).
        boost_count, confirmed = await resolve_effective_booster_level(
            guild.id, member.id, member=member
        )
        if confirmed and boost_count >= 2:
            await self._give_role(guild, member, boost2_id)

        if channel_id:
            channel = guild.get_channel(int(channel_id))
            if channel:
                embed = discord.Embed(
                    title="💜 New Booster.",
                    description=f"{member.mention} just boosted the server! Thank you.",
                    color=0xf47fff)
                if member.display_avatar:
                    embed.set_thumbnail(url=member.display_avatar.url)
                try:
                    await channel.send(embed=embed)
                except Exception:
                    pass

    async def _handle_unboost(self, guild, member, boost1_id, boost2_id, config):
        # Always clear the ended session's ledger if the live member is truly
        # no longer boosting, even when auto_remove_on_unboost is disabled.
        live_member = guild.get_member(member.id) if hasattr(guild, "get_member") else None
        live_member = live_member or member
        if getattr(live_member, "premium_since", None) is None:
            await clear_member_boost_session(guild.id, member.id)

        if not config.get("auto_remove_on_unboost", 1):
            return

        for role_id in [boost1_id, boost2_id]:
            if role_id:
                await Boost._retire_booster_role(
                    guild, member, guild.get_role(int(role_id)), "role", log_failure=True)

        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT DISTINCT role_id FROM reaction_roles
                WHERE guild_id = ? AND booster_only = 1
                UNION
                SELECT DISTINCT o.role_id FROM reaction_role_select_options o
                JOIN reaction_role_selects s ON s.id = o.select_id
                WHERE s.guild_id = ? AND o.booster_only = 1
            """, (guild.id, guild.id))
            booster_roles = await cursor.fetchall()

        for (role_id,) in booster_roles:
            await Boost._retire_booster_role(
                guild, member, guild.get_role(role_id), "booster-only role",
                log_failure=True)

        # FEATURE (dark-fixes pass #2, boost_color_roles): a self-picked
        # color role is a boost perk too, so it comes off on unboost
        # under the same auto_remove_on_unboost setting checked above
        # (this function already returned early if that's disabled).
        color_roles = await get_boost_color_roles(guild.id)
        for cr in color_roles:
            await Boost._retire_booster_role(
                guild, member, guild.get_role(cr["role_id"]), "colour role",
                log_failure=True)

    @staticmethod
    async def _retire_booster_role(guild, member, role, label, *, log_failure=False):
        if role is None:
            # The role was deleted between the unboost and this cleanup, so
            # there is nothing to remove. Logged (when requested) so a genuinely
            # missing role is distinguishable from a removal that never ran.
            if log_failure:
                print(f"[BOOST] {label} no longer exists in guild={guild.id}; "
                      f"nothing to remove for {member.id}")
            return
        from utils.equip_engine import slot_lock
        from utils.timed_ownership import role_removal_blocked

        kept_reason = None
        error = None
        async with slot_lock(guild.id, member.id):
            # Presence and entitlements must both be re-read after acquiring
            # the lock shared with the equip and Shop delivery paths.
            if role not in member.roles:
                return
            # The unboost event that scheduled this retirement may be stale by
            # the time the lock is free: a re-boost can arrive while it waits.
            # `role_removal_blocked(retiring="booster")` deliberately ignores
            # the Booster entitlement, so it cannot notice that. `member` is the
            # live cached object, so this reads the CURRENT boost state.
            if getattr(member, "premium_since", None) is not None:
                print(f"[BOOST] Not retiring {label} {role.id} for {member.id}: "
                      f"member is boosting again")
                return
            kept_reason = await role_removal_blocked(
                guild.id, member.id, int(role.id), retiring="booster", member=member)
            if not kept_reason:
                try:
                    await member.remove_roles(role, reason="Boost ended")
                except Exception as exc:
                    error = exc
        if kept_reason:
            print(f"[BOOST] Keeping {label} {role.id} for {member.id}: still {kept_reason}")
        elif error and log_failure:
            print(f"[BOOST] Failed to remove role: {error}")

    @staticmethod
    async def _retire_level_dropped_booster_role(
        guild, member, role, label, *, required_level: int = 2, log_failure=False
    ):
        """Retire a tier-2+ booster role when per-member boost count drops below
        ``required_level`` while the member remains a tier-1 booster.
        """
        if role is None:
            if log_failure:
                print(f"[BOOST] {label} no longer exists in guild={guild.id}; "
                      f"nothing to remove for {member.id}")
            return
        can_rem, warn = check_bot_role_position(guild, role)
        if not can_rem:
            if log_failure:
                print(f"[BOOST ROLE WARNING] {warn}")
            return
        from utils.equip_engine import slot_lock
        from utils.timed_ownership import role_removal_blocked

        kept_reason = None
        error = None
        async with slot_lock(guild.id, member.id):
            if role not in member.roles:
                return
            cur_level, count_known = await resolve_effective_booster_level(
                guild.id, member.id, member=member
            )
            # Only strip on partial downgrade when the lower count is actually known
            # (or boost ended altogether), and never if they upgraded back in flight.
            if cur_level >= required_level or (cur_level >= 1 and not count_known):
                return
            kept_reason = await role_removal_blocked(
                guild.id, member.id, int(role.id), retiring="booster", member=member)
            if not kept_reason:
                try:
                    await member.remove_roles(role, reason="Boost tier reduced")
                except Exception as exc:
                    error = exc
        if kept_reason:
            print(f"[BOOST] Keeping {label} {role.id} for {member.id}: still {kept_reason}")
        elif error and log_failure:
            print(f"[BOOST] Failed to remove role: {error}")

    async def _give_role(self, guild, member, role_id):
        if not role_id:
            return
        role = guild.get_role(int(role_id))
        if not role:
            print(f"[BOOST] Role {role_id} not found in guild")
            return
        can_assign, warning = check_bot_role_position(guild, role)
        if not can_assign:
            print(f"[BOOST ROLE WARNING] {warning}")
            return
        if role not in member.roles:
            try:
                await member.add_roles(role, reason="Server boost reward")
            except Exception as e:
                print(f"[BOOST] Failed to add role: {e}")

    @app_commands.command(name="boost_setup", description="Configure boost roles")
    @app_commands.checks.has_permissions(administrator=True)
    async def boost_setup(self, interaction: discord.Interaction,
                          boost1_role: discord.Role = None,
                          boost2_role: discord.Role = None,
                          announce_channel: discord.TextChannel = None):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO boost_config
                    (guild_id, boost1_role_id, boost2_role_id, boost2_channel_id, enabled, auto_remove_on_unboost)
                VALUES (?, ?, ?, ?, 1, 1)
                ON CONFLICT(guild_id) DO UPDATE SET
                    boost1_role_id    = excluded.boost1_role_id,
                    boost2_role_id    = excluded.boost2_role_id,
                    boost2_channel_id = excluded.boost2_channel_id
            """, (interaction.guild.id, boost1_role.id if boost1_role else None,
                  boost2_role.id if boost2_role else None,
                  announce_channel.id if announce_channel else None))
            await db.commit()

        warnings = []
        for role in [boost1_role, boost2_role]:
            if role:
                can, warn = check_bot_role_position(interaction.guild, role)
                if not can:
                    warnings.append(warn)

        if boost2_role:
            health = evaluate_bot_guild_boost_collection_health(interaction.guild)
            if health.get("warnings"):
                warnings.extend(health["warnings"])

        embed = discord.Embed(title="Boost System Configured", color=0x57F287)
        if boost1_role:
            embed.add_field(name="1st Boost Role", value=boost1_role.mention)
        if boost2_role:
            embed.add_field(name="2nd Boost Role", value=boost2_role.mention)
        if announce_channel:
            embed.add_field(name="Announce Channel", value=announce_channel.mention)
        if warnings:
            embed.add_field(name="⚠️ Configuration Warnings", value="\n".join(warnings), inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="boosters", description="List current server boosters")
    async def boosters(self, interaction: discord.Interaction):
        boosters = [m for m in interaction.guild.members if m.premium_since]
        if not boosters:
            await interaction.response.send_message("No boosters yet.", ephemeral=True)
            return
        embed = discord.Embed(title=f"💜 Server Boosters ({len(boosters)})", color=0xf47fff)
        # Display boost start date in Cairo (user-facing)
        from utils.timezone import CAIRO_TZ
        def _cairo_date(dt):
            try:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=__import__("datetime", fromlist=["timezone"]).timezone.utc)
                return dt.astimezone(CAIRO_TZ).strftime("%Y-%m-%d")
            except Exception:
                return dt.strftime("%Y-%m-%d") if hasattr(dt, "strftime") else str(dt)
        embed.description = "\n".join(
            f"• {m.mention} — since {_cairo_date(m.premium_since)}" for m in boosters)
        await interaction.response.send_message(embed=embed)

    # ── boost_color_roles feature ────────────────────────────────────
    # FEATURE (dark-fixes pass #2): boost_color_roles had a schema
    # (database.py) with no implementation anywhere — this closes that
    # gap. Lets boosters self-pick a cosmetic color role from an
    # admin-configured list, gated per-role by boost level.

    @app_commands.command(name="boostcolor_add",
                          description="Add a self-pickable color role for boosters (admin)")
    @app_commands.checks.has_permissions(administrator=True)
    async def boostcolor_add(self, interaction: discord.Interaction,
                             role: discord.Role, requires_boost_level: int = 1):
        can_assign, warning = check_bot_role_position(interaction.guild, role)
        if not can_assign:
            await interaction.response.send_message(f"⚠️ {warning}", ephemeral=True)
            return
        if requires_boost_level < 1:
            await interaction.response.send_message(
                "requires_boost_level must be at least 1.", ephemeral=True)
            return
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO boost_color_roles (guild_id, role_id, role_name, requires_boost_level)
                VALUES (?, ?, ?, ?)
            """, (interaction.guild.id, role.id, role.name, requires_boost_level))
            await db.commit()
        note = ""
        if requires_boost_level > 1:
            health = evaluate_bot_guild_boost_collection_health(interaction.guild)
            extra_warn = (
                " " + " ".join(health["warnings"])
                if health.get("warnings")
                else ""
            )
            note = (
                f"\n\nℹ️ Multi-boost tiers rely on Discord boost system messages in "
                f"your server's System Messages Channel during the member's current "
                f"boost session (Discord does not emit partial 2→1 downgrade events)."
                f"{extra_warn}"
            )
        await interaction.response.send_message(
            f"{CHECK_EMOJI} Added {role.mention} as a boost color option "
            f"(requires {requires_boost_level} boost{'s' if requires_boost_level != 1 else ''})."
            + note,
            ephemeral=True)

    @app_commands.command(name="boostcolor_remove",
                          description="Remove a color role from the boost picker (admin)")
    @app_commands.checks.has_permissions(administrator=True)
    async def boostcolor_remove(self, interaction: discord.Interaction, role: discord.Role):
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "DELETE FROM boost_color_roles WHERE guild_id = ? AND role_id = ?",
                (interaction.guild.id, role.id))
            await db.commit()
            removed = cursor.rowcount > 0
        if removed:
            await interaction.response.send_message(
                f"Removed {role.mention} from the boost color picker.", ephemeral=True)
        else:
            await interaction.response.send_message(
                "That role wasn't in the boost color picker.", ephemeral=True)

    @app_commands.command(name="boostcolor_list",
                          description="List configured boost color role options")
    async def boostcolor_list(self, interaction: discord.Interaction):
        options = await get_boost_color_roles(interaction.guild.id)
        if not options:
            await interaction.response.send_message(
                "No boost color roles configured yet. Admins can add some with /boostcolor_add.",
                ephemeral=True)
            return
        embed = discord.Embed(title="🎨 Boost Color Roles", color=0xf47fff)
        for opt in options:
            role = interaction.guild.get_role(opt["role_id"])
            label = role.mention if role else f"(deleted role: {opt['role_name']})"
            embed.add_field(
                name=f"Requires {opt['requires_boost_level']} boost"
                     f"{'s' if opt['requires_boost_level'] != 1 else ''}",
                value=label, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _boostcolor_autocomplete(self, interaction: discord.Interaction, current: str):
        level, _ = await resolve_effective_booster_level(
            interaction.guild.id, interaction.user.id, member=interaction.user
        )
        options = await get_boost_color_roles(interaction.guild.id)
        eligible = [o for o in options if o["requires_boost_level"] <= level]
        return [
            app_commands.Choice(name=o["role_name"], value=str(o["role_id"]))
            for o in eligible
            if current.lower() in o["role_name"].lower()
        ][:25]

    @app_commands.command(name="boostcolor",
                          description="Pick your boost color role")
    @app_commands.describe(color="Choose from the roles you're eligible for")
    @app_commands.autocomplete(color=_boostcolor_autocomplete)
    async def boostcolor(self, interaction: discord.Interaction, color: str):
        level, _ = await resolve_effective_booster_level(
            interaction.guild.id, interaction.user.id, member=interaction.user
        )
        if level < 1:
            await interaction.response.send_message(
                "This is a booster perk — boost the server to unlock a color role.",
                ephemeral=True)
            return

        options = await get_boost_color_roles(interaction.guild.id)
        try:
            target_role_id = int(color)
        except ValueError:
            await interaction.response.send_message(
                "Pick an option from the autocomplete list.", ephemeral=True)
            return

        chosen = next((o for o in options if o["role_id"] == target_role_id), None)
        if not chosen:
            await interaction.response.send_message(
                "That's not a configured color role. Pick one from the list.", ephemeral=True)
            return
        if chosen["requires_boost_level"] > level:
            await interaction.response.send_message(
                f"You need {chosen['requires_boost_level']} boosts for that color "
                f"(you currently have {level}).", ephemeral=True)
            return

        role = interaction.guild.get_role(target_role_id)
        if not role:
            await interaction.response.send_message(
                "That role no longer exists on this server — ask an admin to reconfigure it.",
                ephemeral=True)
            return
        can_assign, warning = check_bot_role_position(interaction.guild, role)
        if not can_assign:
            await interaction.response.send_message(f"⚠️ {warning}", ephemeral=True)
            return

        # Single-select: swap out any other configured color role the
        # member currently holds before assigning the new one, so
        # members don't stack multiple color roles at once.
        other_role_ids = {o["role_id"] for o in options if o["role_id"] != target_role_id}
        from utils.equip_engine import slot_lock
        from utils.timed_ownership import role_removal_blocked
        to_remove_kept = []
        error = None
        async with slot_lock(interaction.guild.id, interaction.user.id):
            to_remove = [r for r in interaction.user.roles if r.id in other_role_ids]
            for candidate in to_remove:
                kept_reason = await role_removal_blocked(
                    interaction.guild.id, interaction.user.id,
                    int(candidate.id), retiring="booster:color",
                    member=interaction.user)
                if kept_reason:
                    to_remove_kept.append(candidate)
                    print(f"[BOOST] Keeping colour role {candidate.id} for "
                          f"{interaction.user.id}: still {kept_reason}")
            to_remove = [r for r in to_remove if r not in to_remove_kept]
            try:
                if to_remove:
                    await interaction.user.remove_roles(*to_remove, reason="Switching boost color")
                if role not in interaction.user.roles:
                    await interaction.user.add_roles(role, reason="Boost color pick")
            except Exception as exc:
                error = exc
        # Respond only after releasing the non-reentrant slot lock.
        if error:
            await interaction.response.send_message(f"Couldn't update your role: {error}", ephemeral=True)
            return

        kept_note = (
            f" Kept {', '.join(r.mention for r in to_remove_kept)} because you "
            f"also own {'it' if len(to_remove_kept) == 1 else 'them'}."
            if to_remove_kept else ""
        )
        await interaction.response.send_message(
            f"🎨 You're now wearing {role.mention}.{kept_note}", ephemeral=True)


async def setup(bot):
    await bot.add_cog(Boost(bot))
