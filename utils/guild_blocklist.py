"""Persistent guild blocklist: keep the bot out of servers an owner/developer blocked.

Configured and enforced entirely at runtime (no env vars). A row in the
``blocked_guilds`` table (created by ``database.init_db()`` with
``CREATE TABLE IF NOT EXISTS``) means the bot must never stay in that guild.

Enforcement points (mirrors ``utils/guild_allowlist.py``, deliberately the
same places instead of a new lifecycle):

  * ``on_guild_join`` (main.py) calls ``handle_join()`` BEFORE any guild
    initialization or setup. A blocked guild is left immediately.
  * ``on_ready`` (main.py) calls ``run_sweep()`` once the gateway is ready:
    every currently connected blocked guild is left.

Fail-safe rules, because a bug here must never take the bot down:

  * the table is read-only for enforcement; nothing in this module ever
    deletes guild economy/inventory/level/settings data;
  * if the blocklist cannot be read, ``handle_join`` logs the error and lets
    the join proceed (the startup sweep re-checks on every boot) instead of
    crashing the join path or leaving a server we cannot verify;
  * ``run_sweep()`` never raises; per-guild leave failures are logged and
    retried on the next boot / join.

The dashboard (``dashboard/api/guild_removal.py``) inserts the block BEFORE
attempting Discord removal, so even a failed removal cannot be undermined by
a re-invite: the next ``on_guild_join`` (or the next startup sweep) leaves.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

import aiosqlite

from utils.db_config import DB_PATH


async def block_guild(guild_id: int, guild_name: str, reason: Optional[str],
                      blocked_by: int, db_path: str = DB_PATH) -> dict:
    """Insert/upsert a block. Called BEFORE any removal attempt. Never deletes data."""
    gid = int(guild_id)
    name = str(guild_name or "").strip()[:200] or f"Server {gid}"
    note = (str(reason).strip()[:500] if reason else "") or None
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(db_path) as db:
        await db.execute("""
            INSERT INTO blocked_guilds (guild_id, guild_name, reason, blocked_at, blocked_by)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                guild_name = excluded.guild_name,
                reason     = excluded.reason,
                blocked_at = excluded.blocked_at,
                blocked_by = excluded.blocked_by
        """, (gid, name, note, now, int(blocked_by)))
        await db.commit()
    return {"guild_id": gid, "guild_name": name, "reason": note,
            "blocked_at": now, "blocked_by": int(blocked_by)}


async def is_guild_blocked(guild_id: int, db_path: str = DB_PATH) -> bool:
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "SELECT 1 FROM blocked_guilds WHERE guild_id = ?", (int(guild_id),))
        return await cursor.fetchone() is not None


async def get_blocked_guild(guild_id: int, db_path: str = DB_PATH) -> Optional[dict]:
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "SELECT guild_id, guild_name, reason, blocked_at, blocked_by "
            "FROM blocked_guilds WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
    if row is None:
        return None
    return {"guild_id": row[0], "guild_name": row[1], "reason": row[2],
            "blocked_at": row[3], "blocked_by": row[4]}


async def list_blocked_guilds(db_path: str = DB_PATH) -> list[dict]:
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "SELECT guild_id, guild_name, reason, blocked_at, blocked_by "
            "FROM blocked_guilds ORDER BY blocked_at DESC")
        rows = await cursor.fetchall()
    return [{"guild_id": r[0], "guild_name": r[1], "reason": r[2],
             "blocked_at": r[3], "blocked_by": r[4]} for r in rows]


async def handle_join(guild) -> bool:
    """Call from on_guild_join BEFORE any initialization.

    Returns False when the guild is blocked (the bot leaves immediately and the
    caller must skip all guild setup). True lets the normal join flow proceed.
    """
    try:
        blocked = await is_guild_blocked(guild.id)
    except Exception as exc:  # fail open: verify against DB at the next sweep/boot
        print(f"[BLOCKLIST] could not check guild {getattr(guild, 'id', '?')}: {exc!r}")
        return True
    if not blocked:
        return True
    print(f"[BLOCKLIST] blocked guild {guild.id} ({getattr(guild, 'name', '?')}) — leaving")
    try:
        await guild.leave()
    except Exception as exc:  # the startup sweep retries on the next boot
        print(f"[BLOCKLIST] could not leave blocked guild {guild.id}: {exc!r}")
    return False


async def run_sweep(bot) -> list[int]:
    """Call once after the gateway is ready. Never raises.

    Leaves every currently connected blocked guild; returns the IDs it managed
    to leave (failures are logged and retried on the next boot).
    """
    try:
        rows = await list_blocked_guilds()
    except Exception as exc:
        print(f"[BLOCKLIST] could not read blocked_guilds: {exc!r}")
        return []
    blocked = {int(r["guild_id"]) for r in rows}
    if not blocked:
        return []
    left: list[int] = []
    for guild in list(getattr(bot, "guilds", []) or []):
        gid = int(getattr(guild, "id", 0) or 0)
        if gid not in blocked:
            continue
        print(f"[BLOCKLIST] sweep: leaving blocked guild {gid} ({getattr(guild, 'name', '?')})")
        try:
            await guild.leave()
            left.append(gid)
        except Exception as exc:
            print(f"[BLOCKLIST] sweep could not leave blocked guild {gid}: {exc!r}")
    return left
