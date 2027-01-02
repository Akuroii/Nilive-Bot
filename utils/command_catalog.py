"""Functional labels only; membership comes from the live tree, never this map."""

from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

RUNTIME_KEY = "command_access.runtime.v1"
GROUPS = {
    "Moderation": [
        "kick",
        "ban",
        "unban",
        "timeout",
        "untimeout",
        "warn",
        "warnings",
        "clearwarnings",
        "purge",
        "lock",
        "unlock",
        "slowmode",
        "modlogs",
        "massban",
        "lockdown",
        "unlockdown",
    ],
    "Economy": [
        "wallet",
        "streak",
        "balance",
        "give",
        "convert",
        "richest",
        "addcoins",
        "removecoins",
        "adddiamonds",
        "removediamonds",
    ],
    "Leveling": [
        "rank",
        "leaderboard",
        "level",
        "setxp",
        "setlevel",
        "resetxp",
        "resetleaderboard",
        "level_test_reset",
        "prestige",
    ],
    "Shop & Inventory": ["inventory"],
    "Tickets": ["ticket_setup", "ticket_add", "ticket_remove", "ticket_close"],
    "Reaction Roles": [
        "reactionrole_create",
        "reactionrole_add",
        "reactionrole_remove",
        "reactionrole_list",
    ],
    "Embed Builder": [
        "embed_create",
        "embed_field",
        "embed_edit",
        "embed_send",
        "embed_list",
        "embed_delete_template",
    ],
    "Triggers & Sticky": [
        "trigger_add",
        "trigger_remove",
        "trigger_list",
        "trigger_toggle",
        "sticky_set",
        "sticky_remove",
        "sticky_list",
    ],
    "Minigames": ["minigames_setup", "minigames_spawn", "minigames_stats"],
    "Missions": ["missions", "mission_create", "mission_list", "mission_remove"],
    "Events & MVP": [
        "event_create",
        "event_list",
        "mvp_scores",
        "mvp_setup",
        "mvp_force",
    ],
    "Creator & Alerts": [
        "youtube_setup",
        "youtube_remove",
        "youtube_list",
        "twitch_setup",
        "twitch_remove",
        "twitch_list",
    ],
    "Server Config": [
        "boost_setup",
        "boost_warnchannel",
        "boosters",
        "boostcolor_add",
        "boostcolor_remove",
        "boostcolor_list",
        "boostcolor",
        "welcome_setup",
        "welcome_test",
        "botprofile_view",
        "backup_now",
        "backup_list",
    ],
    "Utility & Trade": [
        "trade",
        "trade_history",
        "report_setup",
        "report_list",
        "schedule_message",
        "schedule_list",
        "schedule_cancel",
    ],
    "Admin": ["dev_leave_guild", "level_reconcile", "xp_rollback"],
}
COMMAND_GROUP = {name: group for group, names in GROUPS.items() for name in names}


def process_identity(pid=None):
    pid = pid or os.getpid()
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def source_revision():
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in [
        root / "main.py",
        Path(__file__),
        *sorted((root / "cogs").glob("*.py")),
    ]:
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


async def invalidate_runtime_catalog(db_path):
    import aiosqlite
    async with aiosqlite.connect(db_path) as db:
        await db.execute("DELETE FROM guild_settings_kv WHERE guild_id=0 AND key=?", (RUNTIME_KEY,))
        await db.commit()


async def publish_runtime_catalog(bot, db_path):
    import aiosqlite
    from discord.app_commands import Group

    revision = source_revision()
    if getattr(bot, "_command_catalog_source_revision", revision) != revision:
        await invalidate_runtime_catalog(db_path)
        raise RuntimeError("Loaded command source differs from disk; restart before synchronizing.")
    commands = []
    for cmd in bot.tree.get_commands():
        # Context menus are separate surfaces. No command registration occurs here.
        if hasattr(cmd, "type") and int(cmd.type.value) != 1:
            continue
        commands.append(
            {
                "name": cmd.name,
                "group": (
                    None if isinstance(cmd, Group) else COMMAND_GROUP.get(cmd.name)
                ),
                "description": getattr(cmd, "description", ""),
                "default_member_permissions": (
                    str(cmd.default_permissions.value)
                    if cmd.default_permissions is not None
                    else None
                ),
            }
        )
    value = {
        "revision": revision,
        "pid": os.getpid(),
        "birth": process_identity(),
        "published_at": time.time(),
        "commands": commands,
    }
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO guild_settings_kv(guild_id,key,value) VALUES(0,?,?) ON CONFLICT(guild_id,key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP",
            (RUNTIME_KEY, json.dumps(value)),
        )
        await db.commit()


def read_runtime_catalog(db_path):
    with sqlite3.connect(db_path) as db:
        row = db.execute(
            "SELECT value FROM guild_settings_kv WHERE guild_id=0 AND key=?",
            (RUNTIME_KEY,),
        ).fetchone()
    if not row:
        return None
    try:
        value = json.loads(row[0])
        if (
            value["revision"] != source_revision()
            or not value.get("birth")
            or process_identity(value["pid"]) != value["birth"]
        ):
            return None
        return {cmd["name"]: cmd for cmd in value["commands"]}
    except (ValueError, KeyError, TypeError):
        return None
