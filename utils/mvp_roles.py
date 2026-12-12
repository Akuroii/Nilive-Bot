"""Reconcile Discord from the last committed award, never from live scores."""
from __future__ import annotations

import aiosqlite
import discord

from database import DB_PATH
from utils.permissions import check_bot_role_position


async def resolve_member(guild, uid: int, *, fresh=False):
    member = None if fresh else guild.get_member(uid)
    if member is None:
        try:
            member = await guild.fetch_member(uid)
        except discord.NotFound as exc:
            if exc.code == 10007:  # Unknown Member, not Unknown Guild
                return None
            raise
    if getattr(member, "id", None) != uid:
        raise RuntimeError(f"membership unresolved for {uid}")
    return member


async def current_award(db, guild_id):
    """One snapshot shared with other systems' entitlement checks.

    A legacy winner is provable only when history ends exactly at the
    open cursor. After migration the explicit checkpoint wins even if the
    cycle was empty or we skipped an unrecorded gap. Never use MAX(history).
    """
    rows = await (await db.execute("""
        SELECT c.mvp_role_id, COALESCE(s.last_settled_end, h.cycle_end), h.user_id
        FROM mvp_config c LEFT JOIN mvp_cycle_state s USING(guild_id)
        LEFT JOIN mvp_history h ON h.guild_id=c.guild_id
            AND h.cycle_end=COALESCE(s.last_settled_end, s.cycle_start)
        WHERE c.guild_id=? AND c.enabled=1 AND c.mvp_role_id IS NOT NULL
    """, (guild_id,))).fetchall()
    if not rows:
        return None
    return int(rows[0][0]), rows[0][1], {uid for _, _, uid in rows if uid is not None}


# Diagnostic only. A competing assignment never makes a nonwinner eligible
# and this path never edits that feature's configuration or ownership records.
_conflicts = {}


async def _report_conflicts(db, guild_id, rid):
    rows = await (await db.execute("""
        SELECT 'Twitch' FROM twitch_config WHERE guild_id=?1 AND give_role_id=?2 AND enabled=1
        UNION SELECT 'Shop' FROM shop_items WHERE guild_id=?1 AND role_id=?2 AND enabled=1
        UNION SELECT 'Shop/equip' FROM equipped_roles WHERE guild_id=?1 AND role_id=?2
        UNION SELECT 'Timed holding' FROM timed_holdings WHERE guild_id=?1 AND role_id=?2
        UNION SELECT 'Level' FROM leveling_rewards WHERE guild_id=?1 AND role_id=?2
        UNION SELECT 'Prestige' FROM prestige_roles WHERE guild_id=?1 AND role_id=?2
        UNION SELECT 'Booster' FROM boost_config WHERE guild_id=?1 AND enabled=1
            AND ?2 IN (boost1_role_id, boost2_role_id)
        UNION SELECT 'Booster colour' FROM boost_color_roles WHERE guild_id=?1 AND role_id=?2
        UNION SELECT 'Reaction roles' FROM reaction_roles WHERE guild_id=?1 AND role_id=?2
        UNION SELECT 'Reaction select' FROM reaction_role_select_options o
            JOIN reaction_role_selects s ON s.id=o.select_id WHERE s.guild_id=?1 AND o.role_id=?2
        UNION SELECT 'Welcome' FROM welcome_config WHERE guild_id=?1 AND ?2 IN (auto_role_id,rules_role_id)
        UNION SELECT 'Tag mission' FROM tag_missions WHERE guild_id=?1 AND reward_role_id=?2
        UNION SELECT 'Tag partner' FROM tag_partner_rewards WHERE guild_id=?1 AND reward_role_id=?2
        UNION SELECT 'Tickets' FROM ticket_categories,
            json_each(CASE WHEN json_valid(auto_assign_roles) THEN auto_assign_roles END) j
            WHERE guild_id=?1 AND enabled=1 AND CAST(j.value AS TEXT)=CAST(?2 AS TEXT)
        UNION SELECT 'Custom commands' FROM custom_commands,
            json_each(CASE WHEN json_valid(actions) THEN actions END) j
            WHERE guild_id=?1 AND enabled=1 AND j.value='add_role:' || ?2
    """, (guild_id, rid))).fetchall()
    if not rows:
        _conflicts.pop(guild_id, None)
    elif _conflicts.get(guild_id) != (rid, rows):
        _conflicts[guild_id] = rid, rows
        print(f"[MVP] guild={guild_id} role={rid} configuration conflict: "
              f"{', '.join(row[0] for row in rows)}. Use a dedicated MVP role; only winners keep it.")


async def _members(guild):
    cached = {m.id: m for m in guild.members}
    count = getattr(guild, "member_count", None)
    if count is not None and len(cached) == count and getattr(guild, "chunked", True):
        return cached, True, True
    fetched = {}
    try:
        async for member in guild.fetch_members(limit=None):
            fetched[member.id] = member
        expected = getattr(guild, "member_count", None)
        if expected is not None and len(fetched) == expected == count:
            return fetched, True, False
    except Exception as exc:
        print(f"[MVP] guild={guild.id} member enumeration failed: {exc}")
    print(f"[MVP] guild={guild.id} incomplete enumeration: {len(cached)} cached, "
          f"{len(fetched)} fetched, expected={count}; retry next pass")
    return {**cached, **fetched}, False, False


async def reconcile_mvp_role(guild) -> bool:
    """Repair additions AND removals independently of payouts and announcements."""
    from utils.equip_engine import slot_lock

    if getattr(guild, 'unavailable', False) is True:
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        award = await current_award(db, guild.id)
        if not award:
            return True
        rid, end, winners = award
        try:
            await _report_conflicts(db, guild.id, rid)
        except Exception as exc:
            print(f"[MVP] guild={guild.id} role={rid} conflict check failed: {exc}")
    if not end:
        print(f"[MVP] guild={guild.id} no verified settlement yet; not guessing legacy winners")
        return False
    role = guild.get_role(rid)
    allowed, warning = check_bot_role_position(guild, role)
    if not allowed:
        print(f"[MVP] guild={guild.id} role={rid} unresolved: {warning}")
        return False

    members, enumerated, from_cache = await _members(guild)
    complete = enumerated
    holders = {uid for uid, m in members.items() if role in m.roles}
    for uid in sorted(holders ^ winners):
        # Positive membership evidence can justify a grant. Never strip even
        # a known holder from a partial cache or an interrupted REST page.
        if uid not in winners and not enumerated:
            continue
        try:
            async with slot_lock(guild.id, uid):
                # Discord may already have applied the grant before a crash
                # or timeout. A stale gateway miss alone cannot justify a PUT.
                cached = guild.get_member(uid)
                member = (await resolve_member(guild, uid, fresh=True)
                          if uid in winners else members[uid])
                if member is None:  # confirmed departure
                    continue
                # A slow enumeration or another system's slot work can span a
                # settlement or a config change. Never act on a stale award.
                async with aiosqlite.connect(DB_PATH) as db:
                    if await current_award(db, guild.id) != award:
                        print(f"[MVP] guild={guild.id} award changed; retry next pass")
                        return False
                if getattr(guild, 'unavailable', False) is True:
                    return False
                role = guild.get_role(rid)
                allowed, warning = check_bot_role_position(guild, role)
                if not allowed:
                    raise RuntimeError(warning)
                if uid in winners and role not in member.roles:
                    if guild.get_member(uid) is not cached:
                        return False  # changed during verification
                    if cached is None or role not in cached.roles:
                        await member.add_roles(role, reason="MVP of the cycle")
                elif uid not in winners and role in member.roles:
                    # Membership can change while waiting for the slot/DB.
                    if (len(members) != guild.member_count or
                            (from_cache and (not getattr(guild, 'chunked', True)
                                             or len(guild.members) != len(members)))):
                        print(f"[MVP] guild={guild.id} membership changed; retry next pass")
                        return False
                    await member.remove_roles(role, reason="MVP cycle reset")
        except Exception as exc:
            complete = False
            action = "add" if uid in winners else "remove"
            print(f"[MVP] guild={guild.id} user={uid} role={rid} {action} failed; "
                  f"retry next pass: {type(exc).__name__}: {exc}")
    return complete
