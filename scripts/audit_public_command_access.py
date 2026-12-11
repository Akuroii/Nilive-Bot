#!/usr/bin/env python3
"""READ-ONLY production audit for /convert and /trade member accessibility.

Answers, for one guild at a time and without writing anything:

  1. What does Discord's *live registration* say about the command?
     - ``default_member_permissions`` on the global command object
       (``null`` = Everyone, ``"0"`` = Administrator only).
     - Every guild-level permission override for that command.
     - Application-level ("Integrations") overrides that are inherited.
  2. What does the local SQLite state say?
     - ``command_access_policies`` row (visibility mode / role payload).
     - ``command_toggles`` row: enabled, owner_only, role deny/allow lists,
       channel deny/allow lists, cooldown.
  3. Would an ordinary, non-Administrator member be allowed to run it, and if
     not, exactly which layer denies them?

Strictly read-only: only ``GET`` requests to Discord (``requests``), only
``SELECT`` statements against SQLite, and no bot/dashboard process is started.
No tokens or secrets are printed.

Usage::

    # Audit every guild the bot is in (uses bot_guilds / the Discord API).
    python scripts/audit_public_command_access.py

    # Audit one guild, and evaluate one concrete member.
    python scripts/audit_public_command_access.py --guild 123456789012345678 \\
        --member 987654321098765432 --channel 111111111111111111 --json

Environment: ``DISCORD_TOKEN`` (required for the Discord half),
``DATABASE_PATH`` (default ``/app/data/nero.db``).
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from typing import Any

COMMANDS = ("convert", "trade")


# ── Local SQLite (read-only) ────────────────────────────────────────────────

def _connect_ro(db_path: str) -> sqlite3.Connection:
    """Open SQLite strictly read-only so an audit can never mutate production."""
    if not os.path.exists(db_path):
        raise SystemExit(f"Database not found: {db_path}")
    uri = f"file:{os.path.abspath(db_path)}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def read_local_restrictions(db_path: str, guild_id: int) -> dict[str, Any]:
    conn = _connect_ro(db_path)
    try:
        out: dict[str, Any] = {}
        for cmd in COMMANDS:
            policy = conn.execute(
                "SELECT command_name, discord_command_id, access_mode, "
                "role_ids_json, updated_by, updated_at "
                "FROM command_access_policies WHERE guild_id=? AND command_name=?",
                (guild_id, cmd),
            ).fetchone()
            toggle = conn.execute(
                "SELECT enabled, owner_only, allowed_roles, enabled_roles, "
                "disabled_roles, allowed_channels, enabled_channels, "
                "disabled_channels, cooldown_seconds, error_message "
                "FROM command_toggles WHERE guild_id=? AND command_name=?",
                (guild_id, cmd),
            ).fetchone()
            out[cmd] = {
                "command_access_policies": dict(policy) if policy else None,
                "command_toggles": dict(toggle) if toggle else None,
            }
        return out
    except sqlite3.OperationalError as exc:
        return {"error": f"SQLite read failed: {exc}"}
    finally:
        conn.close()


def read_toggles_and_policies(db_path: str, guild_id: int) -> dict[str, Any]:
    """Every ``command_toggles`` + ``command_access_policies`` row for a guild.

    A ``/convert`` or ``/trade`` row with no advanced restriction (plain
    ``enabled=1`` toggle, ``owner_only=0``, no role/channel lists, no cooldown,
    no policy) is reported as a harmless row so a reviewer can tell an
    intentionally-created row apart from a live restriction.
    """
    conn = _connect_ro(db_path)
    try:
        toggles = conn.execute(
            "SELECT command_name, enabled, owner_only, allowed_roles, enabled_roles, "
            "disabled_roles, allowed_channels, enabled_channels, disabled_channels, "
            "cooldown_seconds FROM command_toggles WHERE guild_id=?",
            (guild_id,),
        ).fetchall()
        policies = conn.execute(
            "SELECT command_name, access_mode, role_ids_json, updated_by, updated_at "
            "FROM command_access_policies WHERE guild_id=?",
            (guild_id,),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        return {"error": f"SQLite read failed: {exc}"}
    finally:
        conn.close()

    def _row_restricts(row: dict[str, Any]) -> bool:
        return bool(
            row.get("enabled") in (0, False)
            or row.get("owner_only")
            or _ids(row.get("disabled_roles"))
            or _ids(row.get("enabled_roles"))
            or _ids(row.get("allowed_roles"))
            or _ids(row.get("disabled_channels"))
            or _ids(row.get("enabled_channels"))
            or _ids(row.get("allowed_channels"))
            or row.get("cooldown_seconds")
        )

    toggle_rows = [dict(r) for r in toggles]
    policy_rows = [dict(r) for r in policies]
    return {
        "all_toggle_rows": toggle_rows,
        "toggle_rows": [r for r in toggle_rows if r["command_name"] in COMMANDS],
        "restrictive_toggle_rows": [
            r for r in toggle_rows if r["command_name"] in COMMANDS and _row_restricts(r)
        ],
        "policy_rows": [r for r in policy_rows if r["command_name"] in COMMANDS],
        "other_policy_commands": sorted(
            r["command_name"] for r in policy_rows if r["command_name"] not in COMMANDS
        ),
        "other_toggle_commands": sorted(
            r["command_name"] for r in toggle_rows if r["command_name"] not in COMMANDS
        ),
        "total_toggle_rows": len(toggle_rows),
        "total_policy_rows": len(policy_rows),
    }


def list_known_guilds(db_path: str) -> list[int]:
    conn = _connect_ro(db_path)
    try:
        rows = conn.execute("SELECT guild_id FROM bot_guilds ORDER BY guild_id").fetchall()
        return [int(r[0]) for r in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


# ── Discord (GET only) ─────────────────────────────────────────────────────

def _discord_get(path: str, token: str) -> Any:
    import requests

    resp = requests.get(
        f"https://discord.com/api/v10{path}",
        headers={"Authorization": f"Bot {token}"},
        timeout=15,
    )
    if resp.status_code == 404:
        return None  # e.g. 10066 "no custom overrides" for a guild
    if resp.status_code != 200:
        raise SystemExit(f"Discord GET {path} failed with HTTP {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def resolve_application_id(token: str) -> str:
    me = _discord_get("/users/@me", token)
    return str(me["id"])


def read_live_discord(application_id: str, guild_id: int, token: str) -> dict[str, Any]:
    commands = _discord_get(f"/applications/{application_id}/commands", token) or []
    overrides = (
        _discord_get(
            f"/applications/{application_id}/guilds/{guild_id}/commands/permissions",
            token,
        )
        or []
    )

    by_id = {str(o["id"]): o.get("permissions", []) for o in overrides}
    app_level = by_id.pop(str(application_id), [])

    live = {}
    for cmd in commands:
        if cmd.get("name") not in COMMANDS:
            continue
        live[cmd["name"]] = {
            "id": str(cmd["id"]),
            "type": cmd.get("type"),
            "default_member_permissions": cmd.get("default_member_permissions"),
            "guild_overrides": by_id.get(str(cmd["id"]), []),
        }

    return {
        "application_id": str(application_id),
        "application_level_overrides": app_level,
        "commands": live,
    }


# ── Verdict ───────────────────────────────────────────────────────────────

def member_verdict(
    *,
    command: dict[str, Any],
    local: dict[str, Any],
    application_level_overrides: list[dict[str, Any]],
    member_id: int,
    member_role_ids: set[int],
    member_guild_perms: int,
    is_guild_owner: bool,
    channel_id: int | None,
    guild_id: int,
) -> dict[str, Any]:
    """Explain, layer by layer, whether an ordinary member can run ``command``.

    Mirrors ``utils.command_gating.evaluate_toggle_row`` (the bot's actual gate)
    plus Discord's own registration/override visibility rules, using only
    already-collected data. No network, no writes.
    """
    from dashboard.utils.discord_command_permissions import (
        can_discord_member_use_command,
    )

    reasons: list[str] = []

    discord_visible = can_discord_member_use_command(
        guild_id_str=str(guild_id),
        user_id_str=str(member_id),
        member_role_ids={str(r) for r in member_role_ids},
        user_guild_perms=member_guild_perms,
        is_guild_owner=is_guild_owner,
        command_obj={
            "name": command["id"],
            "default_member_permissions": command["default_member_permissions"],
        },
        application_overrides=application_level_overrides,
        command_overrides=command["guild_overrides"],
    )
    if not discord_visible:
        reasons.append("Discord hides this command from the member (default/override deny)")

    policy = local.get("command_access_policies")
    if policy:
        mode = policy.get("access_mode")
        if mode == "administrators" and not is_guild_owner and not (member_guild_perms & (1 << 3)):
            reasons.append("command_access_policies mode='administrators'")
        elif mode == "roles":
            roles = {int(r) for r in json.loads(policy.get("role_ids_json") or "[]")}
            if not (roles & member_role_ids) and not is_guild_owner and not (member_guild_perms & (1 << 3)):
                reasons.append(f"command_access_policies mode='roles' (needs one of {sorted(roles)})")

    toggle = local.get("command_toggles")
    if toggle:
        if toggle.get("enabled") in (0, False):
            reasons.append("command_toggles.enabled = 0 (command disabled)")
        if toggle.get("owner_only"):
            if not is_guild_owner:
                reasons.append("command_toggles.owner_only = 1 (server owner only)")
        denied_roles = _ids(toggle.get("disabled_roles"))
        if denied_roles & member_role_ids:
            reasons.append(f"legacy disabled_roles match {sorted(denied_roles & member_role_ids)}")
        allowed_roles = _ids(toggle.get("enabled_roles")) or _ids(toggle.get("allowed_roles"))
        if allowed_roles and not (allowed_roles & member_role_ids):
            reasons.append(f"legacy role allowlist {sorted(allowed_roles)} not matched")
        if channel_id is not None:
            denied_channels = _ids(toggle.get("disabled_channels"))
            if channel_id in denied_channels:
                reasons.append("legacy disabled_channels blocks this channel")
            allowed_channels = _ids(toggle.get("enabled_channels")) or _ids(toggle.get("allowed_channels"))
            if allowed_channels and channel_id not in allowed_channels:
                reasons.append(f"legacy channel allowlist {sorted(allowed_channels)} blocks this channel")
        if toggle.get("cooldown_seconds"):
            reasons.append(f"cooldown_seconds = {toggle['cooldown_seconds']} (rate limit, not a block)")

    return {
        "discord_visible": discord_visible,
        "usable": not reasons,
        "blocking_reasons": reasons,
    }


def _ids(raw: Any) -> set[int]:
    if not raw:
        return set()
    if isinstance(raw, (list, set, tuple)):
        return {int(x) for x in raw if str(x).isdigit()}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return set()
    if isinstance(parsed, list):
        return {int(x) for x in parsed if str(x).isdigit()}
    return set()


# ── Main ──────────────────────────────────────────────────────────────────

def audit_guild(
    *,
    db_path: str,
    application_id: str,
    guild_id: int,
    token: str,
    member: dict[str, Any] | None = None,
    channel_id: int | None = None,
) -> dict[str, Any]:
    live = read_live_discord(application_id, guild_id, token)
    local = read_local_restrictions(db_path, guild_id)
    inventory = read_toggles_and_policies(db_path, guild_id)

    result: dict[str, Any] = {
        "guild_id": str(guild_id),
        "application_level_overrides": live["application_level_overrides"],
        "local_scope": {
            "convert_trade_policy_rows": inventory.get("policy_rows"),
            "convert_trade_toggle_rows": inventory.get("toggle_rows"),
            "convert_trade_restrictive_toggle_rows": inventory.get("restrictive_toggle_rows"),
            "all_other_policy_commands": inventory.get("other_policy_commands"),
            "total_toggle_rows": inventory.get("total_toggle_rows"),
            "total_policy_rows": inventory.get("total_policy_rows"),
            "error": inventory.get("error"),
        },
        "commands": {},
    }
    for cmd in COMMANDS:
        cmd_live = live["commands"].get(cmd)
        entry: dict[str, Any] = {
            "registered": cmd_live is not None,
            "live": cmd_live,
            "local": local.get(cmd),
        }
        if cmd_live is not None and member is not None:
            entry["member_verdict"] = member_verdict(
                command=cmd_live,
                local=local.get(cmd) or {},
                application_level_overrides=live["application_level_overrides"],
                member_id=member["id"],
                member_role_ids=set(member["role_ids"]),
                member_guild_perms=member["guild_permissions"],
                is_guild_owner=member["is_guild_owner"],
                channel_id=channel_id,
                guild_id=guild_id,
            )
        result["commands"][cmd] = entry
    return result


def _fetch_member_context(guild_id: int, member_id: int, token: str) -> dict[str, Any]:
    guild = _discord_get(f"/guilds/{guild_id}", token) or {}
    member = _discord_get(f"/guilds/{guild_id}/members/{member_id}", token) or {}
    roles = _discord_get(f"/guilds/{guild_id}/roles", token) or []
    everyone = next((r for r in roles if str(r["id"]) == str(guild_id)), {})
    role_ids = set(member.get("roles") or [])
    role_ids.add(str(guild_id))
    perms = int(everyone.get("permissions") or 0)
    for role in roles:
        if str(role["id"]) in role_ids:
            perms |= int(role.get("permissions") or 0)
    return {
        "id": member_id,
        "role_ids": sorted(role_ids),
        "guild_permissions": perms,
        "is_guild_owner": str(guild.get("owner_id")) == str(member_id),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=os.getenv("DATABASE_PATH", "/app/data/nero.db"))
    parser.add_argument("--guild", type=int, action="append", default=[], help="guild id (repeatable)")
    parser.add_argument("--member", type=int, help="evaluate this member's access")
    parser.add_argument("--channel", type=int, help="evaluate access in this channel")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)

    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("DISCORD_TOKEN is required for the live Discord half of this audit.")

    guild_ids = args.guild or list_known_guilds(args.db)
    if not guild_ids:
        raise SystemExit("No guilds to audit. Pass --guild or make bot_guilds readable.")

    application_id = resolve_application_id(token)
    reports = []
    for guild_id in guild_ids:
        member_ctx = _fetch_member_context(guild_id, args.member, token) if args.member else None
        reports.append(
            audit_guild(
                db_path=args.db,
                application_id=application_id,
                guild_id=guild_id,
                token=token,
                member=member_ctx,
                channel_id=args.channel,
            )
        )

    if args.json:
        print(json.dumps(reports, indent=2))
        return 0

    print(f"Application ID: {application_id}")
    for report in reports:
        print(f"\n=== Guild {report['guild_id']} ===")
        app_ovs = report["application_level_overrides"]
        scope = report["local_scope"]
        print(f"  application-level overrides: {app_ovs or 'none'}")
        print(f"  convert/trade policy rows: {scope['convert_trade_policy_rows'] or 'none'}")
        print(f"  convert/trade toggle rows: {scope['convert_trade_toggle_rows'] or 'none'}")
        print(
            "  convert/trade restrictive toggle rows: "
            f"{scope['convert_trade_restrictive_toggle_rows'] or 'none'}"
        )
        print(
            f"  other commands with policies ({len(scope['all_other_policy_commands'] or [])}): "
            f"{scope['all_other_policy_commands'] or 'none'}"
        )
        print(
            f"  total toggle rows: {scope['total_toggle_rows']}, "
            f"total policy rows: {scope['total_policy_rows']}"
        )
        for cmd, entry in report["commands"].items():
            live = entry["live"]
            if not entry["registered"]:
                print(f"  /{cmd}: NOT REGISTERED globally")
                continue
            dmp = live["default_member_permissions"]
            print(
                f"  /{cmd}: default_member_permissions={dmp!r} "
                f"({'Everyone' if dmp is None else 'RESTRICTED'}) "
                f"guild_overrides={live['guild_overrides'] or 'none'}"
            )
            policy = (entry["local"] or {}).get("command_access_policies")
            toggle = (entry["local"] or {}).get("command_toggles")
            print(f"     policy row: {policy or 'none'}")
            print(f"     toggle row: {toggle or 'none'}")
            verdict = entry.get("member_verdict")
            if verdict:
                print(
                    f"     member verdict: usable={verdict['usable']} "
                    f"discord_visible={verdict['discord_visible']}"
                )
                for reason in verdict["blocking_reasons"]:
                    print(f"       - {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
