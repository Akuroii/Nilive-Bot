"""Shared command gating: dashboard toggles, role/channel rules, access policies, cooldowns.

Single implementation shared between:
- ``NeroCommandTree.interaction_check`` in ``main.py`` (slash commands)
- ``CommandAliases._make_gate`` in ``cogs/command_aliases.py`` (bare-word aliases)
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import sys
import time
from typing import Any, Dict, FrozenSet, Optional, Set, Tuple

import aiosqlite
import discord

from database import DB_PATH, ONLY_OWNER_DEV_IDS

_command_cooldowns: dict[tuple, float] = {}

_COOLDOWN_PRUNE_THRESHOLD = 5000
_COOLDOWN_MAX_AGE_SECONDS = 24 * 60 * 60

MAX_POLICY_ROLES = 99
VALID_POLICY_MODES = ("everyone", "administrators", "roles")

# A gate read that cannot be verified must NEVER let the command run. Before
# these guards, a sqlite3 error (lock, I/O, closed/corrupt DB) propagated out of
# ``check_command_toggles`` into ``NeroCommandTree.interaction_check``, which
# discord.py treats as a failed check -> the HTTP interaction went unanswered
# and the member saw Discord's "This interaction failed" with no explanation.
#
# The gate therefore fails CLOSED with a user-visible reason: the sentinel row
# below classifies as "not allowed" in ``evaluate_toggle_row`` (lookup by an
# impossible command name can never match a policy or toggle), so authorization
# is never granted on a DB error. It is a tuple, not ``None``, precisely because
# ``None`` would mean "no row -> fall through to default access", which could
# allow a command whose real row says ``enabled=0``.
GATE_DB_ERROR_MESSAGE = (
    "Couldn't verify your permissions for this command right now — nothing was "
    "run. Please try again in a moment."
)

# Sentinel returned by the gate loaders when the DB read itself failed. The
# leading ``__db_error__`` access_mode is not a valid policy mode, so
# ``_evaluate_access_policy_gate`` rejects it (fail-closed).
GATE_DB_ERROR_ROW = ("__db_error__", "[]")

# The gate is read BEFORE any command runs, on a path where Discord gives the
# bot only ~3 seconds to acknowledge the interaction. The general-purpose
# 5000 ms busy timeout is longer than that whole window, so a locked database
# produced a 5 s silence and Discord's "This interaction failed" even once the
# read failed cleanly. The gate read is therefore bounded below the ack window
# (fail closed and answer in time) instead of waiting longer than it can reply.
GATE_READ_BUSY_TIMEOUT_MS = 1500

_CACHED_PUBLIC_SLASH_COMMANDS: Optional[FrozenSet[str]] = None


def _prune_command_cooldowns(now: float) -> None:
    if len(_command_cooldowns) < _COOLDOWN_PRUNE_THRESHOLD:
        return
    cutoff = now - _COOLDOWN_MAX_AGE_SECONDS
    stale = [k for k, ts in _command_cooldowns.items() if ts < cutoff]
    for k in stale:
        del _command_cooldowns[k]


TOGGLE_SELECT = """
    SELECT enabled, allowed_roles, allowed_channels, owner_only,
           cooldown_seconds, bypass_cooldown_roles, error_message,
           enabled_roles, disabled_roles, enabled_channels,
           disabled_channels
    FROM command_toggles
    WHERE guild_id = ? AND command_name = ?
"""

POLICY_SELECT = """
    SELECT access_mode, role_ids_json
    FROM command_access_policies
    WHERE guild_id = ? AND command_name = ?
"""


def _resolve_db_path() -> str:
    import database
    return getattr(database, "DB_PATH", DB_PATH)


def _parse_id_set(raw_val) -> set:
    if not raw_val:
        return set()
    if isinstance(raw_val, (list, set)):
        return {int(x) for x in raw_val if str(x).isdigit()}
    try:
        parsed = json.loads(raw_val)
        if isinstance(parsed, list):
            return {int(x) for x in parsed if str(x).isdigit()}
    except Exception:
        pass
    return set()


def _parse_strict_policy_roles(raw_roles: object, guild_id: int) -> Optional[Set[int]]:
    """Strictly parse ``command_access_policies.role_ids_json`` (None on any corruption)."""
    try:
        items = json.loads(raw_roles) if isinstance(raw_roles, str) else raw_roles
    except (ValueError, TypeError):
        return None
    if not isinstance(items, list):
        return None

    parsed: Set[int] = set()
    for item in items:
        if isinstance(item, bool) or item is None:
            return None
        if isinstance(item, int):
            val = item
        elif isinstance(item, str):
            txt = item.strip()
            if not txt or not txt.isascii() or not txt.isdigit() or len(txt) > 20:
                return None
            val = int(txt)
        else:
            return None

        if val <= 0 or val > (1 << 63) - 1:
            return None
        if val == int(guild_id):
            return None
        if val in parsed:
            return None
        parsed.add(val)

    return parsed


def _extract_member_role_ids_and_availability(member) -> Tuple[Set[int], bool]:
    """Return ``(role_id_set, role_data_available)`` without crashing on ``discord.User``."""
    raw_roles = getattr(member, "roles", None)
    if raw_roles is not None:
        out: Set[int] = set()
        for r in raw_roles:
            rid = getattr(r, "id", None)
            if isinstance(rid, int) and not isinstance(rid, bool):
                out.add(rid)
        return out, True

    private_roles = getattr(member, "_roles", None)
    if private_roles is not None:
        try:
            return {int(rid) for rid in private_roles}, True
        except (TypeError, ValueError):
            return set(), False

    return set(), False


def _is_member_discord_administrator(
    member,
    *,
    guild_owner_id: Optional[int] = None,
    guild=None,
) -> bool:
    """Resolve Discord Administrator strictly from reliable guild-level sources.

    Valid sources:
    1. Guild Owner identity (``member.id == guild_owner_id``).
    2. ``discord.Member.guild_permissions.administrator``.
    3. Guild role ``permissions.administrator`` combined with the member's actual role IDs.

    Never consults channel-resolved permissions (``interaction.permissions`` or
    ``channel.permissions_for``), Dashboard ``LEVEL_OWNER``, ``dashboard_users``,
    or bot ``OWNER_DISCORD_ID`` / ``DEV_DISCORD_IDS``.
    """
    member_id = getattr(member, "id", None)
    effective_owner_id = guild_owner_id
    if effective_owner_id is None and guild is not None:
        effective_owner_id = getattr(guild, "owner_id", None)
    if effective_owner_id is None:
        member_guild = getattr(member, "guild", None)
        effective_owner_id = getattr(member_guild, "owner_id", None)

    if effective_owner_id is not None and member_id is not None:
        try:
            if int(member_id) == int(effective_owner_id):
                return True
        except (TypeError, ValueError):
            pass

    guild_perms = getattr(member, "guild_permissions", None)
    if guild_perms is not None:
        return bool(getattr(guild_perms, "administrator", False))

    raw_roles = getattr(member, "roles", None)
    role_ids, has_roles = _extract_member_role_ids_and_availability(member)
    if not has_roles:
        return False

    if raw_roles is not None:
        for role in raw_roles:
            role_perms = getattr(role, "permissions", None)
            if role_perms is not None and bool(getattr(role_perms, "administrator", False)):
                return True

    target_guild = guild or getattr(member, "guild", None)
    if target_guild is not None:
        guild_id_val = getattr(target_guild, "id", None)
        effective_ids = set(role_ids)
        if isinstance(guild_id_val, int):
            effective_ids.add(guild_id_val)
        for g_role in getattr(target_guild, "roles", None) or []:
            grid = getattr(g_role, "id", None)
            if grid in effective_ids:
                g_perms = getattr(g_role, "permissions", None)
                if g_perms is not None and bool(getattr(g_perms, "administrator", False)):
                    return True

    return False


def _has_member_guild_permission_mask(
    member,
    required_mask: int,
    *,
    guild_owner_id: Optional[int] = None,
    guild=None,
) -> bool:
    """Evaluate a required guild-level permission bitmask without channel-permission fallback."""
    if _is_member_discord_administrator(member, guild_owner_id=guild_owner_id, guild=guild):
        return True

    guild_perms = getattr(member, "guild_permissions", None)
    if guild_perms is not None:
        try:
            return (int(guild_perms.value) & int(required_mask)) == int(required_mask)
        except (AttributeError, TypeError, ValueError):
            return False

    role_ids, has_roles = _extract_member_role_ids_and_availability(member)
    if not has_roles:
        return False

    accum = 0
    for role in getattr(member, "roles", None) or []:
        role_perms = getattr(role, "permissions", None)
        if role_perms is not None and hasattr(role_perms, "value"):
            accum |= int(role_perms.value)

    target_guild = guild or getattr(member, "guild", None)
    if target_guild is not None:
        guild_id_val = getattr(target_guild, "id", None)
        effective_ids = set(role_ids)
        if isinstance(guild_id_val, int):
            effective_ids.add(guild_id_val)
        for g_role in getattr(target_guild, "roles", None) or []:
            if getattr(g_role, "id", None) in effective_ids:
                g_perms = getattr(g_role, "permissions", None)
                if g_perms is not None and hasattr(g_perms, "value"):
                    accum |= int(g_perms.value)

    return (accum & int(required_mask)) == int(required_mask)


def _load_authoritative_public_slash_commands() -> FrozenSet[str]:
    """Read ``NeroCommandTree.PUBLIC_SLASH_COMMANDS`` without importing ``main`` or duplicating it."""
    global _CACHED_PUBLIC_SLASH_COMMANDS
    for mod_name in ("main", "__main__"):
        mod = sys.modules.get(mod_name)
        tree_cls = getattr(mod, "NeroCommandTree", None) if mod is not None else None
        pub = getattr(tree_cls, "PUBLIC_SLASH_COMMANDS", None)
        if isinstance(pub, (frozenset, set)):
            return frozenset(pub)

    if _CACHED_PUBLIC_SLASH_COMMANDS is not None:
        return _CACHED_PUBLIC_SLASH_COMMANDS

    main_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "main.py",
    )
    with open(main_path, "r", encoding="utf-8") as fh:
        parsed = ast.parse(fh.read(), filename=main_path)

    for node in parsed.body:
        if isinstance(node, ast.ClassDef) and node.name == "NeroCommandTree":
            for stmt in node.body:
                if (
                    isinstance(stmt, ast.Assign)
                    and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                    and stmt.targets[0].id == "PUBLIC_SLASH_COMMANDS"
                    and isinstance(stmt.value, ast.Call)
                    and stmt.value.args
                    and isinstance(stmt.value.args[0], (ast.Set, ast.List, ast.Tuple))
                ):
                    names = frozenset(
                        str(elt.value)
                        for elt in stmt.value.args[0].elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    )
                    _CACHED_PUBLIC_SLASH_COMMANDS = names
                    return names

    return frozenset()


def resolve_command_default_access(
    command_name: str,
    *,
    tree=None,
    command_obj=None,
    allow_context_menu: bool = False,
):
    """Derive default access behavior from authoritative command registration metadata.

    Returns one of:
    - ``"public"``: ``default_member_permissions = null`` (open by default)
    - ``"admin_only"``: ``default_member_permissions = "0"`` (Administrator / Guild Owner only)
    - ``("permissions", int_mask)``: non-zero ``default_permissions`` bitmask
    - ``"unknown"``: unknown, unregistered, or unsupported command (fails closed)
    """
    clean_name = (command_name or "").strip()
    if not clean_name:
        return "unknown"

    def _from_app_command(obj):
        if isinstance(obj, discord.app_commands.ContextMenu):
            if not allow_context_menu:
                return "unknown"
            dmp = getattr(obj, "default_permissions", None)
            if dmp is None:
                return "public"
            return "admin_only" if int(dmp.value) == 0 else ("permissions", int(dmp.value))

        if isinstance(obj, discord.app_commands.Command):
            root = obj.root_parent or obj
            dmp = getattr(root, "default_permissions", None)
            if dmp is None:
                return "public"
            return "admin_only" if int(dmp.value) == 0 else ("permissions", int(dmp.value))

        if isinstance(obj, discord.app_commands.Group):
            if not allow_context_menu:
                return "unknown"
            root = obj.root_parent or obj
            dmp = getattr(root, "default_permissions", None)
            if dmp is None or int(dmp.value) == 0:
                return "admin_only"
            return ("permissions", int(dmp.value))

        return None

    direct = _from_app_command(command_obj)
    if direct is not None:
        return direct

    if tree is not None and hasattr(tree, "get_command"):
        tree_cmd = tree.get_command(clean_name)
        from_tree = _from_app_command(tree_cmd)
        if from_tree is not None:
            return from_tree
        if hasattr(tree, "get_commands") and bool(tree.get_commands()):
            return "unknown"

    pub_set = getattr(tree, "PUBLIC_SLASH_COMMANDS", None) if tree is not None else None
    if not isinstance(pub_set, (frozenset, set)):
        pub_set = _load_authoritative_public_slash_commands()

    from dashboard.utils.discord_command_permissions import classify_slash_command

    meta = classify_slash_command(clean_name)
    if meta["category"] not in ("A", "B", "C", "D", "E"):
        return "unknown"
    if clean_name in pub_set:
        return "public"
    return "admin_only"


def _evaluate_default_access_gate(
    default_access,
    *,
    member,
    guild_owner_id: Optional[int],
    guild=None,
) -> Tuple[bool, Optional[str]]:
    """Enforce native command registration defaults when no ``command_access_policies`` row exists."""
    if default_access is None or default_access == "public":
        return True, None
    if default_access == "unknown":
        return False, "You don't have permission to use this command."
    if default_access == "admin_only":
        if _is_member_discord_administrator(
            member, guild_owner_id=guild_owner_id, guild=guild
        ):
            return True, None
        return False, "You don't have permission to use this command."
    if (
        isinstance(default_access, tuple)
        and len(default_access) == 2
        and default_access[0] == "permissions"
    ):
        if _has_member_guild_permission_mask(
            member,
            int(default_access[1]),
            guild_owner_id=guild_owner_id,
            guild=guild,
        ):
            return True, None
        return False, "You don't have permission to use this command."
    return False, "You don't have permission to use this command."


def _evaluate_access_policy_gate(
    access_policy,
    *,
    guild_id: int,
    member,
    member_role_ids: Set[int],
    has_member_roles: bool,
    guild_owner_id: Optional[int],
    guild=None,
) -> Tuple[bool, Optional[str]]:
    """Evaluate a ``command_access_policies`` row, failing closed on malformed rows."""
    if isinstance(access_policy, dict):
        mode = access_policy.get("access_mode")
        raw_roles = access_policy.get("role_ids_json", "[]")
    elif isinstance(access_policy, (tuple, list)) and len(access_policy) >= 2:
        mode, raw_roles = access_policy[0], access_policy[1]
    else:
        return False, "You don't have permission to use this command."

    # The DB read itself failed (see load_command_gate_rows). Say so instead of
    # borrowing the permission-denied wording, so a transient outage is not
    # reported to the member as "you are not allowed to use this".
    if mode == GATE_DB_ERROR_ROW[0]:
        return False, GATE_DB_ERROR_MESSAGE

    if not isinstance(mode, str) or mode not in VALID_POLICY_MODES:
        return False, "You don't have permission to use this command."

    policy_roles = _parse_strict_policy_roles(raw_roles, guild_id)
    if policy_roles is None:
        return False, "You don't have permission to use this command."

    if mode in ("everyone", "administrators"):
        if len(policy_roles) != 0:
            return False, "You don't have permission to use this command."
    elif mode == "roles":
        if not (1 <= len(policy_roles) <= MAX_POLICY_ROLES):
            return False, "You don't have permission to use this command."

    if mode == "everyone":
        return True, None

    is_admin_or_owner = _is_member_discord_administrator(
        member,
        guild_owner_id=guild_owner_id,
        guild=guild,
    )
    if mode == "administrators":
        if is_admin_or_owner:
            return True, None
        return False, "You don't have permission to use this command."

    # mode == "roles": require reliable role membership if not Guild Owner / Discord Admin.
    if is_admin_or_owner:
        return True, None
    if has_member_roles and bool(member_role_ids & policy_roles):
        return True, None
    return False, "You don't have permission to use this command."


async def load_toggle_row(guild_id: int, command_name: str):
    async with aiosqlite.connect(_resolve_db_path()) as db:
        await db.execute(f"PRAGMA busy_timeout={GATE_READ_BUSY_TIMEOUT_MS}")
        cursor = await db.execute(TOGGLE_SELECT, (guild_id, command_name))
        return await cursor.fetchone()


async def load_access_policy_row(guild_id: int, command_name: str):
    """Fetch ``(access_mode, role_ids_json)`` from ``command_access_policies``, or ``None``.

    Gracefully returns ``None`` only when ``command_access_policies`` is absent in an
    isolated legacy unit-test DB; any unexpected DB error returns a fail-closed sentinel.
    """
    try:
        async with aiosqlite.connect(_resolve_db_path()) as db:
            await db.execute(f"PRAGMA busy_timeout={GATE_READ_BUSY_TIMEOUT_MS}")
            cursor = await db.execute(POLICY_SELECT, (guild_id, command_name))
            return await cursor.fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table: command_access_policies" in str(exc).lower():
            return None
        return GATE_DB_ERROR_ROW
    except Exception:
        return GATE_DB_ERROR_ROW


async def load_command_gate_rows(guild_id: int, command_name: str):
    """Read the toggle + access-policy rows the gate evaluates.

    Never raises: an unreadable gate is reported as ``GATE_DB_ERROR_ROW`` for
    ``access_policy``, which ``evaluate_toggle_row`` rejects (fail-closed), so a
    transient DB error cannot silently pass a disabled or restricted command.
    """
    if (
        load_toggle_row is _DEFAULT_LOAD_TOGGLE_ROW
        and load_access_policy_row is _DEFAULT_LOAD_ACCESS_POLICY_ROW
    ):
        try:
            async with aiosqlite.connect(_resolve_db_path()) as db:
                await db.execute(f"PRAGMA busy_timeout={GATE_READ_BUSY_TIMEOUT_MS}")
                cur_toggle = await db.execute(TOGGLE_SELECT, (guild_id, command_name))
                toggle_row = await cur_toggle.fetchone()
                try:
                    cur_pol = await db.execute(POLICY_SELECT, (guild_id, command_name))
                    policy_row = await cur_pol.fetchone()
                except sqlite3.OperationalError as exc:
                    if "no such table: command_access_policies" in str(exc).lower():
                        policy_row = None
                    else:
                        policy_row = GATE_DB_ERROR_ROW
                except Exception:
                    policy_row = GATE_DB_ERROR_ROW
            return toggle_row, policy_row
        except Exception as exc:
            print(f"[command_gating] gate read failed for guild={guild_id} "
                  f"command={command_name}: {type(exc).__name__}: {exc}")
            return None, GATE_DB_ERROR_ROW

    try:
        toggle_row = await load_toggle_row(guild_id, command_name)
    except Exception as exc:
        print(f"[command_gating] toggle read failed for guild={guild_id} "
              f"command={command_name}: {type(exc).__name__}: {exc}")
        return None, GATE_DB_ERROR_ROW
    policy_row = await load_access_policy_row(guild_id, command_name)
    return toggle_row, policy_row


_DEFAULT_LOAD_TOGGLE_ROW = load_toggle_row
_DEFAULT_LOAD_ACCESS_POLICY_ROW = load_access_policy_row


def check_command_cooldown(
    guild_id: int,
    command_name: str,
    member,
    cooldown_seconds,
    bypass_cooldown_roles,
    cooldowns: Optional[Dict[tuple, float]] = None,
    now: Optional[float] = None,
) -> Tuple[bool, Optional[str]]:
    """Shared cooldown + bypass-role check used by both slash gating and !afk."""
    if cooldowns is None:
        cooldowns = _command_cooldowns
    try:
        cd = int(cooldown_seconds) if cooldown_seconds is not None else 0
    except (TypeError, ValueError):
        cd = 0
    if cd <= 0:
        return True, None
    bypass_roles = set()
    if bypass_cooldown_roles:
        try:
            bypass_roles = {int(r) for r in json.loads(bypass_cooldown_roles)}
        except Exception:
            pass
    member_role_ids = {r.id for r in getattr(member, "roles", [])}
    if not (member_role_ids & bypass_roles):
        if now is None:
            now = time.time()
        if cooldowns is _command_cooldowns:
            _prune_command_cooldowns(now)
        key = (guild_id, getattr(member, "id", None), command_name)
        last = cooldowns.get(key, 0)
        if now - last < cd:
            remaining = round(cd - (now - last), 1)
            return False, f"Slow down — try again in {remaining}s."
        cooldowns[key] = now
    return True, None



def evaluate_toggle_row(
    row,
    guild_id: int,
    command_name: str,
    member,
    channel_id: int,
    guild_owner_id: Optional[int],
    cooldowns: Dict[tuple, float],
    now: Optional[float] = None,
    *,
    access_policy=None,
    default_access=None,
    guild=None,
) -> Tuple[bool, Optional[str]]:
    """Pure half of the gate: evaluates ``command_toggles`` + ``command_access_policies``."""
    if default_access == "unknown":
        return False, "You don't have permission to use this command."
    if not row and access_policy is None:
        return _evaluate_default_access_gate(
            default_access,
            member=member,
            guild_owner_id=guild_owner_id,
            guild=guild,
        )

    member_role_ids, has_member_roles = _extract_member_role_ids_and_availability(member)

    # Set when this command is "Only Server Owner" (owner_only=1) and the
    # current member is the actual guild owner or an explicitly configured
    # ONLY_OWNER_DEV_IDS developer. That identity is a higher privilege tier
    # than Discord Administrator for this one command on purpose: it bypasses
    # the role blacklist and the access-policy/default-access block below.
    # Channel restrictions and cooldown are NOT bypassed — they are evaluated
    # further down regardless of this flag.
    owner_dev_authorized = False

    if row:
        (
            enabled,
            allowed_roles,
            allowed_channels,
            owner_only,
            cooldown_seconds,
            bypass_cooldown_roles,
            error_message,
            enabled_roles,
            disabled_roles,
            enabled_channels,
            disabled_channels,
        ) = row

        if not enabled:
            return False, (
                error_message
                or f"`/{command_name}` is currently disabled on this server."
            )

        if owner_only:
            member_id = getattr(member, "id", None)
            is_real_guild_owner = guild_owner_id is not None and member_id == guild_owner_id
            is_configured_dev = member_id is not None and member_id in ONLY_OWNER_DEV_IDS
            if not (is_real_guild_owner or is_configured_dev):
                return False, "This command is restricted to the server owner."
            owner_dev_authorized = True

        if not owner_dev_authorized:
            # Role blacklist
            dis_roles = _parse_id_set(disabled_roles)
            if dis_roles and (member_role_ids & dis_roles):
                return False, "You don't have permission to use this command."
    else:
        allowed_roles = None
        allowed_channels = None
        cooldown_seconds = 0
        bypass_cooldown_roles = None
        enabled_roles = None
        enabled_channels = None
        disabled_channels = None

    # Access policy supersedes legacy enabled_roles / allowed_roles when present.
    # When absent, authoritative default_permissions applies FIRST and legacy
    # enabled_roles / allowed_roles can only narrow (never widen) native access.
    if not owner_dev_authorized:
        if access_policy is not None:
            pol_ok, pol_msg = _evaluate_access_policy_gate(
                access_policy,
                guild_id=guild_id,
                member=member,
                member_role_ids=member_role_ids,
                has_member_roles=has_member_roles,
                guild_owner_id=guild_owner_id,
                guild=guild,
            )
            if not pol_ok:
                return False, pol_msg
        else:
            def_ok, def_msg = _evaluate_default_access_gate(
                default_access,
                member=member,
                guild_owner_id=guild_owner_id,
                guild=guild,
            )
            if not def_ok:
                return False, def_msg

            if row:
                allow_roles = _parse_id_set(enabled_roles) or _parse_id_set(allowed_roles)
                if allow_roles and (not has_member_roles or not (member_role_ids & allow_roles)):
                    return False, "You don't have permission to use this command."

    if not row:
        return True, None

    # Channel blacklist
    dis_channels = _parse_id_set(disabled_channels)
    if dis_channels and channel_id in dis_channels:
        return False, "This command can't be used in this channel."

    # Channel whitelist
    allow_channels = _parse_id_set(enabled_channels) or _parse_id_set(allowed_channels)
    if allow_channels and channel_id not in allow_channels:
        return False, "This command can't be used in this channel."

    if cooldown_seconds and cooldown_seconds > 0:
        return check_command_cooldown(
            guild_id,
            command_name,
            member,
            cooldown_seconds,
            bypass_cooldown_roles,
            cooldowns=cooldowns,
            now=now,
        )

    return True, None


async def check_command_toggles(
    guild_id: int,
    command_name: str,
    member,
    channel_id: int,
    cooldowns: Dict[tuple, float],
    now: Optional[float] = None,
    guild_owner_id: Optional[int] = None,
    *,
    guild=None,
    tree=None,
    command_obj=None,
    allow_context_menu: bool = False,
    default_access=None,
) -> Tuple[bool, Optional[str]]:
    """Read the guild's toggle + access-policy rows for ``command_name`` and evaluate them.

    Never raises: any failure to read or evaluate the gate denies the command
    with a user-visible reason (fail-closed). Raising here would instead escape
    into ``interaction_check`` and leave the interaction unanswered.
    """
    try:
        row, access_policy = await load_command_gate_rows(guild_id, command_name)
        if guild is None:
            guild = getattr(member, "guild", None)
        if guild_owner_id is None and guild is not None:
            guild_owner_id = getattr(guild, "owner_id", None)
        if default_access is None:
            default_access = resolve_command_default_access(
                command_name,
                tree=tree,
                command_obj=command_obj,
                allow_context_menu=allow_context_menu,
            )
        if now is None:
            now = time.time()
        return evaluate_toggle_row(
            row,
            guild_id,
            command_name,
            member,
            channel_id,
            guild_owner_id,
            cooldowns,
            now,
            access_policy=access_policy,
            default_access=default_access,
            guild=guild,
        )
    except Exception as exc:
        import traceback
        print(f"[command_gating] gate evaluation failed for guild={guild_id} "
              f"command={command_name}: {type(exc).__name__}: {exc}")
        traceback.print_exc()
        return False, GATE_DB_ERROR_MESSAGE


__all__ = (
    "TOGGLE_SELECT",
    "POLICY_SELECT",
    "resolve_command_default_access",
    "evaluate_toggle_row",
    "check_command_toggles",
    "load_toggle_row",
    "load_access_policy_row",
    "load_command_gate_rows",
    "GATE_DB_ERROR_MESSAGE",
    "GATE_DB_ERROR_ROW",
    "GATE_READ_BUSY_TIMEOUT_MS",
)
