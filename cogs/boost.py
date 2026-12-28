import time as _time

import discord
from discord.ext import commands, tasks
from discord import app_commands
import aiosqlite
from database import DB_PATH
from datetime import datetime, timezone
from utils.permissions import check_bot_role_position
from utils.equip_engine import slot_lock
from utils import boost_roles
from utils.boost_roles import (
    assignable, conflicts_with_mvp, current_member, deliver_pending, enforce, expect_removal, observe, requirements, reset_runtime_state, take_removal,
    managed_roles, reconcile_inactive_locked, retire_locked, session_statuses, verified_member, warn,
)
from utils.emoji import CHECK_EMOJI
from utils.task_lifecycle import ensure_started, wait_until_client_ready
from utils.boost_ledger import (
    clear_member_boost_session,
    evaluate_bot_guild_boost_collection_health,
    is_boost_system_message,
    normalize_premium_since,
    record_boost_system_message,
    resolve_effective_booster_level,
    scan_guild_boost_history,
    summarize_guild_boosters_verification,
)


# Admin-tampering warning dedupe: suppress a repeat alert for the same
# guild/member/role within this window (duplicate/delayed gateway events).
_TAMPER_DEDUPE_SECONDS = 300
_tamper_alerted: dict[tuple[int, int, int], float] = {}


async def _get_warn_channel_id(guild_id: int) -> int | None:
    async with aiosqlite.connect(DB_PATH) as db:
        row = await (await db.execute(
            "SELECT value FROM guild_settings_kv WHERE guild_id=? AND key='boost:warn_channel_id'",
            (guild_id,))).fetchone()
    if not row or not row[0]:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        warn((guild_id, 'tamper_channel'),
             f"guild={guild_id} Booster warning channel setting is malformed; ignored")
        return None


def _as_id(raw):
    """Role/channel snowflakes come back as TEXT from the dashboard forms."""
    if raw in (None, '', 0, '0'):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


async def get_boost_config(guild_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT * FROM boost_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        if row:
            cols = [d[0] for d in cursor.description]
            config = dict(zip(cols, row))
            # SQLite is dynamically typed and the Dashboard stores picker
            # values as TEXT while /boost_setup stores integers. Every consumer
            # (tamper detection, offline retirement, role lookups) compares
            # these ids against discord.Role.id, so normalize once, here.
            for key in ('boost1_role_id', 'boost2_role_id', 'boost2_channel_id'):
                if key in config:
                    config[key] = _as_id(config[key])
            return config
    return {}


def _configured_rewards(config) -> set[int]:
    return {rid for rid in (_as_id(config.get('boost1_role_id')),
                            _as_id(config.get('boost2_role_id'))) if rid}


async def _claim_welcome(guild_id, user_id, session, channel_id):
    # A reconnect can redeliver the same transition, even without any role
    # configured. Commit a single attempted-send watermark per guild/member
    # BEFORE Discord. An unknown send outcome is not permission to resend.
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("""
            INSERT INTO guild_settings_kv(guild_id, key, value)
            SELECT guild_id, ?, ? FROM boost_config
            WHERE guild_id=? AND enabled=1 AND boost2_channel_id=?
            ON CONFLICT(guild_id,key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
            WHERE guild_settings_kv.value < excluded.value
        """, (f'boost:welcome:{user_id}', session, guild_id, channel_id))
        await db.commit()
        return cursor.rowcount == 1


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

    This synchronous helper only reports the Member shape. Reward decisions
    also use resolve_effective_booster_level for current-session evidence.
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
        reset_runtime_state()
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
        """Collect evidence, restore documented rewards, retire unearned roles."""
        scan_result = await scan_guild_boost_history(guild)
        config = await get_boost_config(guild.id)
        if not config.get('enabled') or getattr(guild, 'unavailable', False) is True:
            return scan_result
        if scan_result.get('status') == 'incomplete_members':
            warn((guild.id, 'members'), f"guild={guild.id} incomplete member cache; retrying history next pass")
        rewards = _configured_rewards(config)
        if not rewards:
            await self._reconcile_holders(guild)
            scan_result['booster_summary'] = await summarize_guild_boosters_verification(guild)
            return scan_result
        for rid in rewards:
            assignable(guild, rid)  # report a broken mapping even without a pending delivery
        for member in list(getattr(guild, 'members', None) or ()):
            session = normalize_premium_since(getattr(member, 'premium_since', None))
            if not session:
                continue
            try:
                # Only a reward the member does NOT hold can be a restoration,
                # so the extra read is skipped for the common (complete) case.
                missing = {rid for rid in rewards if not boost_roles.holds(member, rid)}
                prior = await session_statuses(guild.id, member.id, session, missing) if missing else {}
                outcomes = await self._sync_rewards(guild, member, session)
                await self._warn_restorations(guild, member, session, prior, outcomes,
                                              live=False)
            except Exception as exc:
                print(f"[BOOST] guild={guild.id} user={member.id} reconciliation failed: {exc}")
        if config.get('auto_remove_on_unboost'):
            # A delivered reward can outlive a full unboost during downtime.
            # Only inspect current, documented deliveries, never arbitrary holders.
            async with aiosqlite.connect(DB_PATH) as db:
                rows = await (await db.execute("""
                    SELECT user_id,role_id,session_premium_since,status,updated_at FROM (
                        SELECT *, ROW_NUMBER() OVER (PARTITION BY user_id,role_id
                            ORDER BY session_premium_since DESC) AS recency
                        FROM member_boost_role_state WHERE guild_id=?
                    ) WHERE recency=1 AND status IN ('delivered','in_flight','removing')
                """, (guild.id,))).fetchall()
            for uid, rid, session, status, stamp in rows:
                if rid not in rewards or not current_member(guild, uid, None):
                    continue
                try:
                    async with slot_lock(guild.id, uid):
                        await reconcile_inactive_locked(guild, uid, rid, session, status, stamp)
                except Exception as exc:
                    print(f"[BOOST] guild={guild.id} user={uid} role={rid} retirement failed: {exc}")
        # After documented deliveries (stamped path): everyone else holding a role.
        await self._reconcile_holders(guild)
        scan_result['booster_summary'] = await summarize_guild_boosters_verification(guild)
        return scan_result

    async def _reconcile_holders(self, guild):
        """Judge every cached role holder, with or without a ledger record.

        Sequential, so periodic work never fans out. Uncached members are not
        judged, and each removal is re-verified with Discord.
        """
        async with aiosqlite.connect(DB_PATH) as db:
            config = await get_boost_config(guild.id)
            tiers = {config.get(k): n for k, n in (('boost1_role_id', 1), ('boost2_role_id', 2))
                     if config and config.get(k)}
            managed = set((await requirements(db, guild.id, tiers))[0])
        for member in list(getattr(guild, 'members', None) or ()):
            if not managed.intersection(r.id for r in getattr(member, 'roles', None) or ()):
                continue
            try:
                await enforce(guild, member.id)
            except Exception as exc:
                warn((guild.id, member.id, 'holder'), f"guild={guild.id} user={member.id} role check failed: {exc}")

    async def _reconcile_prestige(self, member):
        from utils.prestige import sync_prestige_roles, get_effective_prestige, handle_vi_full_unboost
        # Full unboost (premium_since -> None) removes VI ownership+activation+role atomically
        try:
            await handle_vi_full_unboost(self.bot, member.guild, member)
        except Exception as e:
            print(f"[BOOST] VI unboost handling failed: {e}")
        # Core VI expiry is independent of optional boost/reaction/color roles.
        effective = await get_effective_prestige(member.guild.id, member.id, member=member)
        await sync_prestige_roles(self.bot, member.guild, member, effective_tier=effective)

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
                except discord.NotFound as exc:
                    guild = self.bot.get_guild(guild_id)
                    if exc.code == 10007 and guild and guild.get_member(user_id) is None:
                        await expire_vi_activation(guild_id, user_id, before=observed_at)
                    else:
                        print(f"[BOOST] guild={guild_id} user={user_id} departure unconfirmed: {exc}")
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

        res = await record_boost_system_message(guild, message, live_event=True)
        # The live event proves nothing about older, unscanned messages.
        # Only the contiguous history reader may advance its checkpoint.
        if not res.get("recorded"):
            return
        session = res["session_premium_since"]
        member = current_member(guild, res["user_id"], session)
        if member:
            await self._sync_rewards(guild, member, session)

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
        ended = normalize_premium_since(getattr(member, 'premium_since', None))
        # A queued departure may predate a rejoin/activation, even with an
        # empty cache. Confirm absence via fetch; failure is not evidence.
        try:
            current = await _resolve_member(
                self.bot, member.guild.id, member.id, raise_not_found=True)
        except discord.NotFound as exc:
            if exc.code != 10007 or member.guild.get_member(member.id) is not None:
                return
            await expire_vi_activation(member.guild.id, member.id, before=observed_at)
            if ended and member.guild.get_member(member.id) is None:
                await clear_member_boost_session(member.guild.id, member.id, ended_session=ended)
            return
        if current is not None:
            await self._reconcile_prestige(current)
            # A cached non-booster is not a confirmed departure. Never issue
            # an unscoped DELETE for a missing/stale departure timestamp.
            if ended and current_member(member.guild, member.id, None):
                try:
                    inactive = await verified_member(member.guild, member.id, None)
                except Exception as exc:
                    print(f"[BOOST] guild={member.guild.id} user={member.id} unboost unverified: {exc}")
                    return
                if inactive:
                    await clear_member_boost_session(member.guild.id, member.id, ended_session=ended)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        guild = after.guild
        old = normalize_premium_since(before.premium_since)
        session = normalize_premium_since(after.premium_since)
        had, has = {r.id for r in before.roles}, {r.id for r in after.roles}
        added, dropped = has - had, had - has
        for rid in added:  # the removal echo always precedes a re-add echo
            take_removal(guild.id, after.id, rid)
        # Nero's own removals are not a member opting out.
        dropped = {rid for rid in dropped
                   if not take_removal(guild.id, after.id, rid)}
        if not old and not session:
            if added:  # e.g. a Booster role handed to a non-booster
                await enforce(guild, after.id)
            return
        current = current_member(guild, after.id, session)
        if not current:
            return  # stale transition or unknown current session
        # discord.py can mutate the same cached Member during an await.
        removed = dropped if old == session else set()
        if old != session:
            # Prestige VI and per-session evidence are independent of the
            # optional custom-role configuration, even when it is disabled.
            try:
                await self._reconcile_prestige(current)
            except Exception as exc:
                print(f"[BOOST] guild={guild.id} user={after.id} Prestige reconciliation failed: {exc}")
            if not current_member(guild, after.id, session):
                return
            if not session:
                try:
                    if not await verified_member(guild, after.id, None):
                        return
                except Exception as exc:
                    print(f"[BOOST] guild={guild.id} user={after.id} unboost unverified: {exc}")
                    return
            await clear_member_boost_session(guild.id, after.id,
                keep_session_premium_since=session, ended_session=old if not session else None)

        config = await get_boost_config(guild.id)
        if not config.get('enabled') or not current_member(guild, after.id, session):
            return
        b1, b2 = config.get('boost1_role_id'), config.get('boost2_role_id')
        if not session:
            await self._handle_unboost(guild, after, b1, b2, config, ended_session=old)
        elif session != old:
            await self._handle_new_boost(guild, after, b1, b2, config.get('boost2_channel_id'), config)
        else:
            # Real Members have no per-member count. Only a known wrapper
            # transition can establish a partial downgrade, never a guild count.
            from utils.timed_ownership import _booster_level_for
            previous, was_known = _booster_level_for(before)
            level, known = _booster_level_for(after)
            gained = known and level >= 2 and previous < 2
            tampered = {rid for rid in removed if rid in _configured_rewards(config)}
            # A verified tier drop (only a wrapper carrying a per-member count
            # can produce one) needs its own retirement pass even when no role
            # changed in this event.
            verified_drop = known and was_known and level < previous
            if not (gained or added or tampered or verified_drop):
                return
            # A reward that was documented as delivered in this session and is
            # now missing is a RESTORATION, not a first grant: snapshot the
            # ledger before observe() rewrites it, so a warning can never be
            # raised for something Nero has not actually restored.
            prior = (await session_statuses(guild.id, after.id, session, tampered)
                     if tampered else {})
            outcomes = await self._sync_rewards(
                guild, after, session, removed=removed,
                earned={2} if gained else (), deliver=(gained or bool(tampered)))
            await self._warn_restorations(guild, after, session, prior, outcomes,
                                          live=True)
            if known and was_known and level < previous and config.get('auto_remove_on_unboost', 1):
                if b2 and level < 2:
                    await Boost._retire_level_dropped_booster_role(
                        guild, after, guild.get_role(b2), '2nd-boost role',
                        required_level=2, log_failure=True, reward=True)
                for cr in await get_boost_color_roles(guild.id):
                    needed = int(cr.get('requires_boost_level') or 1)
                    if needed > level:
                        await Boost._retire_level_dropped_booster_role(
                            guild, after, guild.get_role(cr['role_id']), 'colour role',
                            required_level=needed, log_failure=True)

    async def _sync_rewards(self, guild, member, session, *, new_session=False,
                            earned=(), removed=(), deliver=True):
        # Like live ledger evidence, pure observation is serialized by SQLite.
        # A removal must be able to invalidate pending work while its worker
        # holds slot_lock for a slow REST preflight. Mutations still take it.
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute('BEGIN IMMEDIATE')
            pending = await observe(db, guild, member.id, session, new_session=new_session,
                                    earned=earned, removed=removed, deliver=deliver)
            await db.commit()
        # Every sync path lands here, so unearned roles are removed (or retried) here.
        await enforce(guild, member.id)
        outcomes = {}
        if deliver:
            for rid in pending:
                outcomes[rid] = await self._give_role(guild, member, rid, session=session)
        return outcomes

    async def _give_role(self, guild, member, role_id, *, session=None):
        """Deliver one reserved reward and report what Discord confirmed."""
        if not role_id:
            return boost_roles.NOT_PENDING
        session = session or normalize_premium_since(member.premium_since)
        if not session:
            return boost_roles.NOT_PENDING
        async with slot_lock(guild.id, member.id):
            try:
                return await deliver_pending(guild, member.id, int(role_id), session)
            except Exception as exc:
                print(f"[BOOST] guild={guild.id} user={member.id} role={role_id} delivery failed: {exc}")
                return boost_roles.UNCERTAIN

    async def _warn_restorations(self, guild, member, session, prior, outcomes,
                                 *, live):
        """Warn only for a documented delivery whose restoration is confirmed.

        ``prior`` is the pre-pass ledger snapshot; ``outcomes`` is what
        deliver_pending() actually got back from Discord. A role that was
        never documented as delivered in this session (first grant), an
        ambiguous/failed request, or a role Nero did not re-add produces no
        alert. Warning failures never escape into reconciliation.
        """
        for rid, outcome in (outcomes or {}).items():
            if outcome != boost_roles.DELIVERED:
                continue
            if prior.get(int(rid)) != 'delivered':
                continue
            role = guild.get_role(int(rid))
            if role is None:
                continue
            try:
                await self._notify_admin_tamper(guild, member, role,
                                                restored=True, live=live)
            except Exception as exc:
                warn((guild.id, member.id, int(rid), 'alert'),
                     f"guild={guild.id} user={member.id} role={rid} warning failed: {exc}")

    async def _handle_new_boost(self, guild, member, boost1_id, boost2_id, channel_id, config):
        session = normalize_premium_since(member.premium_since)
        if not session or not current_member(guild, member.id, session):
            return
        await self._sync_rewards(guild, member, session, new_session=True)

        if channel_id and current_member(guild, member.id, session):
            channel = guild.get_channel(int(channel_id))
            if channel:
                embed = discord.Embed(
                    title="💜 New Booster.",
                    description=f"{member.mention} just boosted the server! Thank you.",
                    color=0xf47fff)
                if member.display_avatar:
                    embed.set_thumbnail(url=member.display_avatar.url)
                if (not await _claim_welcome(guild.id, member.id, session, channel_id)
                        or not current_member(guild, member.id, session)):
                    return
                try:
                    await channel.send(embed=embed)
                except Exception as exc:
                    print(f"[BOOST] guild={guild.id} announcement failed: {exc}")

    async def _handle_unboost(self, guild, member, boost1_id, boost2_id, config, *, ended_session=None):
        if not config.get("auto_remove_on_unboost", 1):
            return

        # Every Booster-governed role in one pass: the configured reward tiers,
        # the self-picked colour roles and the Booster-only Reaction Roles.
        # Either reward slot may be Discord's own native, integration-managed
        # Server Booster role -- _retire_booster_role -> retire_locked ->
        # assignable() refuses to touch it via is_discord_managed_role, so it
        # is safe to include it here unconditionally. A role that is both a
        # reward and a colour is retired once.
        async with aiosqlite.connect(DB_PATH) as db:
            managed = await managed_roles(db, guild.id)
        for rid, info in managed.items():
            if not boost_roles.holds(member, rid):
                continue
            label = boost_roles._label(info)
            await Boost._retire_booster_role(
                guild, member, guild.get_role(rid), label, log_failure=True,
                session=ended_session if boost_roles.REWARD_KIND in info['kinds'] else None,
                reward=boost_roles.REWARD_KIND in info['kinds'])

    @staticmethod
    async def _retire_booster_role(guild, member, role, label, *, log_failure=False,
                                   session=None, required_level=None, reward=False):
        if role is None:
            if log_failure:
                warn((guild.id, label), f"guild={guild.id} {label} no longer exists")
            return
        async with slot_lock(guild.id, member.id):
            try:
                await retire_locked(guild, member.id, role, label, session=session,
                                    required_level=required_level, reward=reward)
            except Exception as exc:
                print(f"[BOOST] guild={guild.id} user={member.id} role={role.id} retirement failed: {exc}")

    @staticmethod
    async def _retire_level_dropped_booster_role(
        guild, member, role, label, *, required_level=2, log_failure=False, reward=False
    ):
        session = normalize_premium_since(member.premium_since)
        if session:
            await Boost._retire_booster_role(
                guild, member, role, label, session=session, required_level=required_level,
                log_failure=log_failure, reward=reward)

    async def _notify_admin_tamper(self, guild, member, role, *, restored, live=False):
        """Report a CONFIRMED restoration of a removed Booster reward role.

        Callers must pass ``restored=True`` only after Discord confirmed the
        role is on the member (``deliver_pending`` returned DELIVERED). The
        actor is attributed from the Audit Log only for a live removal, only
        when exactly one matching entry is inside a tight window, and never
        when it is Nero itself. Everything else reports "unknown"; nothing is
        guessed and nothing is accused. Returns True when a warning was sent.
        Failure to warn never affects reconciliation (the caller also guards).
        """
        try:
            if not restored:
                return False
            dedupe_key = (guild.id, member.id, role.id)
            now = _time.monotonic()
            last = _tamper_alerted.get(dedupe_key)
            if last is not None and now - last < _TAMPER_DEDUPE_SECONDS:
                return False
            if len(_tamper_alerted) > 4096:
                _tamper_alerted.pop(next(iter(_tamper_alerted)))
            channel_id = await _get_warn_channel_id(guild.id)
            if not channel_id:
                return False
            channel = guild.get_channel(channel_id)
            me = getattr(guild, 'me', None)
            usable = (channel is not None and hasattr(channel, 'send')
                      and me is not None and hasattr(channel, 'permissions_for'))
            if usable:
                try:
                    usable = bool(channel.permissions_for(me).send_messages)
                except Exception:
                    usable = False
            if not usable:
                warn((guild.id, 'tamper_channel'),
                     f"guild={guild.id} configured Booster warning channel {channel_id} unusable")
                return False

            actor = None
            audit_unavailable = False
            if live:
                # Only a live removal can be correlated with confidence: the
                # Audit Log entry is written within seconds of the gateway
                # event. A delayed/offline removal is reported as unattributed
                # instead of guessing from whatever entry is newest.
                try:
                    actor, audit_unavailable = await self._audit_removal_actor(
                        guild, member, role)
                except Exception as exc:
                    audit_unavailable = True
                    print(f"[BOOST] guild={guild.id} audit log lookup failed: {exc}")
                if actor is not None and getattr(actor, 'bot', False) and me and actor.id == me.id:
                    return False  # Nero's own removal is not administrator tampering

            embed = discord.Embed(title="Booster Role Protection", color=0xED4245,
                                   timestamp=datetime.now(timezone.utc))
            embed.add_field(name="Member", value=getattr(member, 'mention', str(member.id)),
                            inline=False)
            embed.add_field(name="Role", value=getattr(role, 'mention', str(role.id)),
                            inline=False)
            if actor is not None:
                embed.add_field(name="Audit actor",
                                value=f"{actor.mention} (verified via Audit Log)", inline=False)
            elif not live:
                embed.add_field(name="Audit actor",
                                value="Unknown — the removal was detected by periodic "
                                      "reconciliation, so the actor cannot be verified",
                                inline=False)
            elif audit_unavailable:
                embed.add_field(name="Audit actor",
                                value="Unknown — Audit Log is unavailable to Nero "
                                      "(grant View Audit Log to enable attribution)",
                                inline=False)
            else:
                embed.add_field(name="Audit actor",
                                value="Unknown — Audit Log could not verify the action",
                                inline=False)
            embed.add_field(
                name="Result",
                value="The role had been delivered and was removed while the member "
                      "still qualified. Nero restored it (confirmed by Discord). "
                      "Configured removal is not a valid opt-out for Booster rewards.",
                inline=False)
            try:
                await channel.send(embed=embed)
            except Exception as exc:
                print(f"[BOOST] guild={guild.id} Booster tampering warning send failed: {exc}")
                return False
            _tamper_alerted[dedupe_key] = now
            return True
        except Exception as exc:
            print(f"[BOOST] guild={getattr(guild, 'id', '?')} Booster warning path failed: {exc}")
            return False

    @staticmethod
    async def _audit_removal_actor(guild, member, role, *, limit=15, max_age=120):
        """(actor, audit_unavailable) for THIS member and THIS role removal.

        discord.py maps a member_role_update entry's ``$remove`` roles into
        ``entry.before.roles`` (and ``$add`` into ``entry.after.roles``), so an
        entry is only accepted when the role is in ``before`` and absent from
        ``after``. The first such entry wins ONLY if it is inside the window;
        otherwise attribution stops (unknown) rather than blaming a neighbour.
        """
        if not hasattr(guild, 'audit_logs'):
            return None, True
        try:
            async for entry in guild.audit_logs(
                    limit=limit, action=discord.AuditLogAction.member_role_update):
                target = getattr(entry, 'target', None)
                if target is None or getattr(target, 'id', None) != member.id:
                    continue
                before_ids = {r.id for r in (getattr(entry.before, 'roles', None) or [])}
                after_ids = {r.id for r in (getattr(entry.after, 'roles', None) or [])}
                if role.id in before_ids and role.id not in after_ids:
                    created = getattr(entry, 'created_at', None)
                    if created is None:
                        return None, False
                    age = (datetime.now(timezone.utc) - created).total_seconds()
                    return (entry.user if 0 <= age <= max_age else None), False
        except discord.Forbidden:
            warn((guild.id, 'audit_log_perm'),
                 f"guild={guild.id} missing View Audit Log permission; "
                 f"Booster tampering actor cannot be verified")
            return None, True
        except discord.HTTPException as exc:
            print(f"[BOOST] guild={guild.id} audit log lookup failed: {exc}")
            return None, True
        return None, False

    @app_commands.command(name="boost_warnchannel",
                           description="Set the channel for Booster role tampering warnings")
    @app_commands.checks.has_permissions(administrator=True)
    async def boost_warnchannel(self, interaction: discord.Interaction,
                                 channel: discord.TextChannel = None):
        async with aiosqlite.connect(DB_PATH) as db:
            if channel is None:
                await db.execute(
                    "DELETE FROM guild_settings_kv WHERE guild_id=? AND key='boost:warn_channel_id'",
                    (interaction.guild.id,))
                await db.commit()
                return await interaction.response.send_message(
                    "Booster tampering warnings disabled.", ephemeral=True)
            if not channel.permissions_for(interaction.guild.me).send_messages:
                return await interaction.response.send_message(
                    f"I can't send messages in {channel.mention}.", ephemeral=True)
            await db.execute("""
                INSERT INTO guild_settings_kv (guild_id, key, value, updated_at)
                VALUES (?, 'boost:warn_channel_id', ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, key) DO UPDATE SET
                    value = excluded.value, updated_at = CURRENT_TIMESTAMP
            """, (interaction.guild.id, str(channel.id)))
            await db.commit()
        await interaction.response.send_message(
            f"Booster tampering warnings will be sent to {channel.mention}.", ephemeral=True)

    @app_commands.command(name="boost_setup", description="Configure boost roles")
    @app_commands.checks.has_permissions(administrator=True)
    async def boost_setup(self, interaction: discord.Interaction,
                          boost1_role: discord.Role = None,
                          boost2_role: discord.Role = None,
                          announce_channel: discord.TextChannel = None):
        for role in (boost1_role, boost2_role):
            if role:
                can, warning = check_bot_role_position(interaction.guild, role)
                if not can:
                    return await interaction.response.send_message(warning, ephemeral=True)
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
        session = normalize_premium_since(interaction.user.premium_since)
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
        from utils.timed_ownership import role_removal_blocked
        guild, uid = interaction.guild, interaction.user.id
        to_remove_kept = []
        error = None

        async def verified_pick():
            live = await verified_member(guild, uid, session)
            member = current_member(guild, uid, session)
            if not session or not live or not member:
                raise ValueError("Your boost session has changed.")
            if options != await get_boost_color_roles(guild.id):
                raise ValueError("The configured colors have changed. Please choose again.")
            async with aiosqlite.connect(DB_PATH) as db:
                if await conflicts_with_mvp(db, guild.id, target_role_id):
                    raise ValueError("That color conflicts with the exclusive MVP role.")
                level, _ = await resolve_effective_booster_level(guild.id, uid, member=live, db=db)
            from utils.timed_ownership import _booster_level_for
            cached_level, known = _booster_level_for(member)
            needed = chosen["requires_boost_level"]
            if (level < needed or (known and cached_level < needed)
                    or current_member(guild, uid, session) is not member):
                raise ValueError("Your boost eligibility has changed.")
            can_assign, warning = check_bot_role_position(guild, guild.get_role(target_role_id))
            if not can_assign:
                raise ValueError(warning)
            return live

        async with slot_lock(guild.id, uid):
            try:
                member = await verified_pick()
                for candidate in list(member.roles):
                    if candidate.id not in other_role_ids:
                        continue
                    kept_reason = await role_removal_blocked(
                        guild.id, uid, candidate.id, retiring="booster:color", member=member)
                    if kept_reason:
                        to_remove_kept.append(candidate)
                        print(f"[BOOST] Keeping colour role {candidate.id} for {uid}: still {kept_reason}")
                        continue
                    member = await verified_pick()
                    can_remove, warning = check_bot_role_position(guild, guild.get_role(candidate.id))
                    if not can_remove:
                        raise ValueError(warning)
                    if candidate in member.roles:
                        expect_removal(guild.id, uid, candidate.id)
                        await member.remove_roles(candidate, reason="Switching boost color")
                member = await verified_pick()
                if role not in member.roles:
                    await member.add_roles(role, reason="Boost color pick")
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
