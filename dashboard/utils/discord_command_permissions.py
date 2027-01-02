"""Discord Application Command Permissions service & Command Eligibility Matrix.

Security & architectural invariants:
- Bot token (``Authorization: Bot <DISCORD_TOKEN>``) is used strictly for
  read-only registry, guild override, guild role, and guild member inspection.
- User OAuth2 Bearer token (``Authorization: Bearer <access_token>`` from
  ``require_privileged_oauth_token()``) is used strictly for single-command
  ``PUT /applications/{app_id}/guilds/{guild_id}/commands/{cmd_id}/permissions``.
- Tokens, ciphertexts, client secrets, and raw upstream response bodies are
  never logged or returned in API payloads.
- Role hierarchy checks for command-permission edits are evaluated strictly
  against the authenticating Discord user, never Nero's bot role.
- Unknown or newly registered commands fail closed (non-delegable) until
  explicitly classified in the audited matrix.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import tempfile
import threading
import time
from typing import Any, Iterable
import requests as _req

from dashboard.utils.discord_guild_cache import get_or_load
from dashboard.utils.role_validation import resolve_bot_user_id

DISCORD_API = "https://discord.com/api/v10"

CHAT_INPUT_COMMAND_TYPE = 1

PERM_TYPE_ROLE = 1
PERM_TYPE_USER = 2
PERM_TYPE_CHANNEL = 3

DISCORD_MAX_PERMISSION_OVERWRITES = 100
MAX_SELECTED_ROLES = DISCORD_MAX_PERMISSION_OVERWRITES - 1  # 99 (+1 @everyone deny)
GLOBAL_REGISTRY_REFRESH_COOLDOWN_SECONDS = 15.0

ACCESS_MODE_EVERYONE = "everyone"
ACCESS_MODE_ADMINISTRATORS = "administrators"
ACCESS_MODE_ROLES = "roles"
VALID_ACCESS_MODES: tuple[str, ...] = (
    ACCESS_MODE_EVERYONE,
    ACCESS_MODE_ADMINISTRATORS,
    ACCESS_MODE_ROLES,
)

# ── Frontend error contract ───────────────────────────────────────────────────
# Single source of truth for user-facing text for every error code the Command
# Access API can return. ``dashboard/app.py`` passes this mapping into the
# Commands page as ``window.__ACCESS_ERROR_MESSAGES__`` so the browser never
# invents or omits a message. The regression suite asserts that the frontend
# contract stays in sync with this dictionary (see
# tests/test_command_access_manager_ui.py).
COMMAND_ACCESS_USER_MESSAGES: dict[str, str] = {
    # Static / request validation (dashboard/app.py access endpoints)
    "no_guild_selected": "No server is selected. Choose a server before managing command visibility.",
    "MISSING_GUILD_CONTEXT": "Missing server context. Reload the Commands page and try again.",
    "unauthenticated": "You are not logged in. Sign in again and retry.",
    "invalid_json": "The request was malformed. Reload the page and try again.",
    "invalid_confirm_replace": "Malformed replacement confirmation. Reload and try again.",
    "invalid_command": "That command name is not valid.",
    "command_excluded": "This command is permanently restricted to the bot owners/developers and cannot be configured per server.",
    "command_admin_locked": "This command requires Discord Administrator and cannot be delegated to other roles.",
    "unsupported_command_type": "This is not a configurable Discord slash command.",
    "command_not_registered": "This command is no longer registered with Discord.",
    "command_unclassified": "This command is not classified yet, so changes are locked (fail-closed).",
    "confirm_replace_required": "Saving replaces existing user or channel overrides in Discord. Confirm to continue.",
    "oauth_vault_unconfigured": "Server-side Discord authorization is not configured. Contact the bot administrator.",
    "oauth_step_up_required": "Additional Discord authorization is required before command permissions can be changed.",
    "oauth_reauth_required": "Your Discord authorization expired or was revoked. Re-authorize and retry.",
    "oauth_refresh_unavailable": "Discord authorization refresh is temporarily unavailable. Try again shortly.",
    "app_level_conflict": "A server-wide Discord Integration permission is broader than this command policy. Review Discord Server Settings → Integrations → this bot and remove the conflicting role or user access.",
    "database_unavailable": "The local policy database is unavailable. No Discord changes were made.",
    "persistence_outcome_indeterminate": "Discord accepted the change but the local save could not be verified. Refresh before retrying; no rollback was performed.",
    "persistence_superseded_no_rollback": "The policy changed elsewhere while saving. Refresh the authoritative state; your change was not rolled back.",
    "persistence_failed_uncompensated": "Discord accepted the change but the local save failed and automatic rollback could not be confirmed. Refresh before retrying.",
    "persistence_failed_compensated": "The local save failed, so Discord permissions were rolled back to their previous state.",
    # Policy request validation (validate_policy_request)
    "invalid_guild_id": "The server identifier is invalid.",
    "invalid_mode": "Choose a valid visibility setting: Everyone, Administrators only, or Selected roles.",
    "unexpected_role_ids": "Roles cannot be selected for this visibility setting.",
    "invalid_role_ids": "One or more selected roles are invalid.",
    "empty_role_ids": "Select at least one role for the 'Selected roles' visibility setting.",
    "too_many_roles": "Too many roles selected. Discord allows at most 99 roles per command.",
    "everyone_role_forbidden": "The @everyone role cannot be selected. Use the 'Everyone' mode instead.",
    "duplicate_role_ids": "Duplicate roles were selected. Remove duplicates and try again.",
    # Live Discord authorization (evaluate_discord_user_command_authority)
    "discord_insufficient_permissions": "Discord requires Server Owner, Administrator, or both Manage Server and Manage Roles to change command visibility.",
    "deleted_or_unknown_role": "One or more selected roles no longer exist on this Discord server.",
    "command_not_usable_by_actor": "You cannot currently use this command in Discord. A Server Owner or Discord Administrator must perform the initial access grant.",
    "missing_manage_channels_permission": "Replacing existing channel-specific overrides requires the Manage Channels permission in Discord.",
    "user_override_replace_requires_admin": "Replacing existing user-specific overrides requires Server Owner or Discord Administrator.",
    "role_hierarchy_violation": "Your highest Discord role must be strictly above every role being added to or removed from this command.",
    "discord_not_guild_member": "You are not a member of this Discord server.",
    "invalid_context": "The Discord server context could not be verified.",
    # Discord REST failures (fetch_* / put_and_verify_command_permissions)
    "bot_token_unavailable": "The bot token is unavailable, so Discord state could not be read.",
    "application_id_unavailable": "The Discord application id could not be resolved.",
    "discord_registry_error": "Discord command registration could not be read.",
    "discord_guild_fetch_failed": "The Discord server could not be read.",
    "discord_member_fetch_failed": "Your Discord membership could not be read.",
    "discord_roles_fetch_failed": "Discord roles could not be read.",
    "discord_network_error": "A network error occurred while contacting Discord. Try again.",
    "discord_forbidden": "Discord refused this change. Check the bot's permissions and role hierarchy.",
    "command_not_found": "This command is no longer registered on Discord; the command registry was refreshed.",
    "rate_limited": "Discord rate-limited the request. Wait a moment and retry.",
    "discord_put_failed": "Discord rejected the permission update. Try again shortly.",
    "discord_verification_mismatch": "Discord did not confirm the requested permissions. Refresh before retrying.",
    "discord_guild_or_app_not_found": "Discord could not find this server or application.",
    "discord_permissions_read_error": "Discord command permissions could not be read.",
    "discord_malformed_response": "Discord returned an unexpected response. Try again.",
    # Legacy settings endpoint guard (informs the Access Policy control)
    "legacy_role_allowlist_superseded": "Who can use this command is managed by its Command Visibility policy above. The legacy role allowlist is disabled and no longer changes command access.",
    # Legacy aliases kept so old bookmarks/logs never render an empty message.
    "unauthorized": "You are not authorized to manage command visibility.",
    "forbidden": "Discord permissions or role hierarchy prevent this change.",
    "verification_mismatch": "Discord did not confirm the requested permissions.",
    "compensation_failed": "Partial failure: Discord update and recovery could not be confirmed. Refresh before retrying.",
    "command_access_conflict": "Access changed elsewhere. Refresh the authoritative state before retrying.",
}

# ── Effective restriction (single source of truth for the Restricted state) ──
# ``compute_effective_restriction`` is the ONLY place that decides whether a
# command counts as restricted for the dashboard's Restricted statistic/filter
# and row chip. The ``/commands`` page render, the ``/api/commands/access``
# payload, and the browser's live refresh all consume this one definition, so a
# command can never be "restricted" in one place and "unrestricted" in another.
RESTRICTION_REASON_POLICY_ADMINISTRATORS = "policy_administrators"
RESTRICTION_REASON_POLICY_ROLES = "policy_roles"
# A stored policy row exists but the runtime evaluator rejects its persisted
# access mode or role payload, so invocation is denied regardless of the mode.
RESTRICTION_REASON_STORED_POLICY_INVALID = "stored_policy_invalid"
RESTRICTION_REASON_DISCORD_DEFAULT = "discord_default"
RESTRICTION_REASON_LEGACY_RULES = "legacy_rules"
RESTRICTION_REASON_LEGACY_OWNER_ONLY = "legacy_owner_only"
RESTRICTION_REASON_LOCKED_ADMINISTRATORS = "locked_administrators"
RESTRICTION_REASON_LOCKED_PERMANENT = "locked_permanent"

RESTRICTION_REASON_LABELS: dict[str, str] = {
    RESTRICTION_REASON_POLICY_ADMINISTRATORS: "Administrators only",
    RESTRICTION_REASON_POLICY_ROLES: "Selected roles",
    RESTRICTION_REASON_STORED_POLICY_INVALID: "Saved policy not enforced by Discord",
    RESTRICTION_REASON_DISCORD_DEFAULT: "Discord default",
    RESTRICTION_REASON_LEGACY_RULES: "Legacy role/channel rules",
    RESTRICTION_REASON_LEGACY_OWNER_ONLY: "Server owner only",
    RESTRICTION_REASON_LOCKED_ADMINISTRATORS: "Administrators only",
    RESTRICTION_REASON_LOCKED_PERMANENT: "Permanently locked",
}

# Labels for the *effective Discord* reasons returned by
# ``evaluate_effective_command_access`` (the ``effective_restriction_reasons``
# payload field). These are administrator-facing explanations; the raw codes
# stay in the API/logs for diagnostics.
EFFECTIVE_RESTRICTION_REASON_LABELS: dict[str, str] = {
    "command_not_configurable": "Not configurable for this command",
    "required_discord_permissions": "Required Discord permissions",
    "default_member_permissions_bitmask": "Restricted by Discord's default permissions",
    "default_member_permissions_restricted": "Restricted by Discord's default permissions",
    "command_everyone_denied": "Denied for @everyone in Discord",
    "inherited_everyone_denied": "Denied for @everyone by the application default",
    "role_denied": "Denied for a Discord role",
    "user_denied": "Denied for a Discord user",
    "all_channels_blocked": "Blocked in all Discord channels",
    "channel_allowlist_restricted": "Restricted to specific Discord channels",
    "channel_denied": "Blocked in a Discord channel",
}

# User-facing labels for the ``policy_kind`` classification and the
# ``sync_status`` values returned by ``compute_policy_sync_status``. The raw
# identifiers stay in the API/logs; the page renders these explanations.
POLICY_KIND_LABELS: dict[str, str] = {
    "delegable": "Configurable",
    "delegable_with_permissions": "Configurable — requires Discord permissions",
    "delegable_with_caveats": "Configurable — see notes",
    "admin_locked": "Administrators only",
    "excluded": "Permanently locked",
    "unclassified_locked": "Locked — unclassified",
    "prefix_only": "Prefix command — not a Discord slash command",
    "retired": "Retired — not a Discord slash command",
    "context_menu": "Context menu — not configurable",
    "unsupported_type": "Not a Discord slash command",
}

SYNC_STATUS_LABELS: dict[str, str] = {
    "unconfigured": "No policy saved",
    "in_sync": "Synced with Discord",
    "discord_drift": "Discord differs from saved policy",
    "invalid_stored_policy": "Saved policy invalid",
    "command_re_registered": "Command re-registered",
    "command_renamed": "Command renamed",
    "command_deleted_or_unavailable": "Command missing from Discord",
}

# Readable explanations for ``inherited_restrictions`` entries (application-level
# overrides inherited by a command). The API keeps the raw ids/type/permission.
INHERITED_RESTRICTION_LABELS: dict[str, str] = {
    "everyone_denied": "@everyone is denied by the application default",
    "role_denied": "a Discord role is denied",
    "user_denied": "a Discord user is denied",
    "all_channels_denied": "all channels are denied",
    "channel_denied": "a Discord channel is denied",
    "channel_allowed": "access is limited to specific channels",
}


def discord_default_is_restrictive(default_member_permissions: object) -> bool:
    """True when Discord's registration default denies ``@everyone``.

    ``None``/empty means the command is open to everyone by default. ``"0"``
    means no member permission satisfies the default (Discord's administrator
    override still applies), and any other non-empty bitmask requires specific
    guild permissions. Both restrictive shapes are treated the same here; the
    caller decides whether to surface the detail.
    """
    if default_member_permissions is None:
        return False
    return bool(str(default_member_permissions).strip())


def compute_effective_restriction(
    *,
    policy_kind: str | None = None,
    locked_mode: str | None = None,
    stored_mode: str | None = None,
    legacy_restricted: bool = False,
    legacy_role_allowlist_restricted: bool = False,
    legacy_owner_only: bool = False,
    default_member_permissions: object = None,
    registered_slash_command: bool = True,
    stored_policy_rejected_by_runtime: bool = False,
) -> dict[str, Any]:
    """Return ``{"restricted": bool, "reasons": [reason_code, ...]}``.

    Restriction sources, in reporting order:

    * permanently locked category A commands (bot-owner/developer only);
    * category B commands locked to Discord Administrator;
    * a saved policy whose persisted payload the runtime policy evaluator
      rejects, so invocation is denied regardless of its stored mode;
    * a saved ``administrators`` / ``roles`` visibility policy;
    * Discord's own restrictive ``default_member_permissions`` when no custom
      policy overrides it (an explicit ``everyone`` policy does override it,
      matching :func:`evaluate_effective_command_access`);
    * legacy rules that runtime enforcement still applies.

    ``legacy_restricted`` covers the legacy deny/channel rules that
    :func:`utils.command_gating.evaluate_toggle_row` keeps enforcing even when
    a visibility policy exists (``disabled_roles``, ``disabled_channels`` and
    the channel allowlist). ``legacy_role_allowlist_restricted`` covers the
    legacy ``enabled_roles`` / ``allowed_roles`` allowlist, which the runtime
    skips whenever a saved policy row exists; it only restricts when no policy
    is authoritative, so a saved policy cannot be reported as restricted by a
    superseded allowlist. ``legacy_owner_only`` covers the legacy owner-only
    toggle, which :func:`utils.command_gating.evaluate_toggle_row` enforces
    before (and independently of) any visibility policy.

    ``stored_policy_rejected_by_runtime`` must be derived from the stored row's
    runtime-relevant fields (access mode and role payload), because the parser's
    generic ``valid`` flag also covers Discord sync metadata such as a malformed
    ``discord_command_id`` that runtime authorization never consults. The
    runtime evaluator (:func:`utils.command_gating._evaluate_access_policy_gate`)
    denies an unknown access mode or a malformed/ill-sized role payload, so the
    dashboard must report those rows as restricted instead of falling through to
    an unrestricted Discord default. Fail closed; an empty/invalid value is
    treated as rejected.

    Non-Discord catalog entries (prefix/retired/context-menu) are never given an
    invented Discord visibility policy; only a real legacy rule can restrict
    them.
    """
    reasons: list[str] = []

    if not registered_slash_command:
        # Do not invent a Discord visibility policy for non-Discord entries.
        if legacy_restricted or legacy_role_allowlist_restricted:
            reasons.append(RESTRICTION_REASON_LEGACY_RULES)
        if legacy_owner_only:
            reasons.append(RESTRICTION_REASON_LEGACY_OWNER_ONLY)
        return {"restricted": bool(reasons), "reasons": reasons}

    policy_authoritative = stored_mode in (
        ACCESS_MODE_EVERYONE,
        ACCESS_MODE_ADMINISTRATORS,
        ACCESS_MODE_ROLES,
    )
    stored_policy_invalid = bool(stored_policy_rejected_by_runtime)

    if policy_kind == "excluded":
        reasons.append(RESTRICTION_REASON_LOCKED_PERMANENT)
    elif policy_kind == "admin_locked" or locked_mode == ACCESS_MODE_ADMINISTRATORS:
        reasons.append(RESTRICTION_REASON_LOCKED_ADMINISTRATORS)
    elif stored_policy_invalid:
        # The persisted row exists, but the runtime policy gate denies it: an
        # unknown access mode or a role payload it rejects. Report restricted
        # rather than letting the mode fall through to an unrestricted Discord
        # default (or being reported as an unrestricted Everyone policy).
        reasons.append(RESTRICTION_REASON_STORED_POLICY_INVALID)
    elif stored_mode == ACCESS_MODE_ADMINISTRATORS:
        reasons.append(RESTRICTION_REASON_POLICY_ADMINISTRATORS)
    elif stored_mode == ACCESS_MODE_ROLES:
        reasons.append(RESTRICTION_REASON_POLICY_ROLES)
    elif stored_mode == ACCESS_MODE_EVERYONE:
        # An explicit Everyone policy overrides Discord's registration default
        # (see evaluate_effective_command_access), so the default no longer
        # restricts this command.
        pass
    elif discord_default_is_restrictive(default_member_permissions):
        reasons.append(RESTRICTION_REASON_DISCORD_DEFAULT)

    if legacy_restricted or (
        legacy_role_allowlist_restricted and not policy_authoritative
    ):
        reasons.append(RESTRICTION_REASON_LEGACY_RULES)

    if legacy_owner_only:
        reasons.append(RESTRICTION_REASON_LEGACY_OWNER_ONLY)

    return {"restricted": bool(reasons), "reasons": reasons}


def restriction_reason_labels(reasons: object) -> list[str]:
    """Map reason codes to display labels, dropping unknown/empty entries."""
    if not isinstance(reasons, (list, tuple)):
        return []
    return [
        RESTRICTION_REASON_LABELS[str(reason)]
        for reason in reasons
        if str(reason) in RESTRICTION_REASON_LABELS
    ]


def effective_restriction_reason_labels(reasons: object) -> list[str]:
    """Map effective-Discord reason codes to administrator-facing labels."""
    if not isinstance(reasons, (list, tuple)):
        return []
    return [
        EFFECTIVE_RESTRICTION_REASON_LABELS[str(reason)]
        for reason in reasons
        if str(reason) in EFFECTIVE_RESTRICTION_REASON_LABELS
    ]


# Exact Discord permission bitmasks
PERM_KICK_MEMBERS = 1 << 1            # 0x2
PERM_BAN_MEMBERS = 1 << 2             # 0x4
PERM_ADMINISTRATOR = 1 << 3           # 0x8
PERM_MANAGE_CHANNELS = 1 << 4         # 0x10
PERM_MANAGE_GUILD = 1 << 5            # 0x20
PERM_VIEW_CHANNEL = 1 << 10           # 0x400
PERM_MANAGE_MESSAGES = 1 << 13        # 0x2000
PERM_READ_MESSAGE_HISTORY = 1 << 16   # 0x10000
PERM_MANAGE_ROLES = 1 << 28           # 0x10000000
PERM_MODERATE_MEMBERS = 1 << 40       # 0x10000000000

# Discord Permissions specification: timed-out non-Admin, non-Owner members
# retain only VIEW_CHANNEL and READ_MESSAGE_HISTORY while timed out.
TIMEOUT_RETAINED_PERMS_MASK = PERM_VIEW_CHANNEL | PERM_READ_MESSAGE_HISTORY

PERMISSION_METADATA: dict[str, dict[str, Any]] = {
    "administrator": {
        "flag": "administrator",
        "label": "Administrator",
        "bit": str(PERM_ADMINISTRATOR),
        "int_bit": PERM_ADMINISTRATOR,
    },
    "kick_members": {
        "flag": "kick_members",
        "label": "Kick Members",
        "bit": str(PERM_KICK_MEMBERS),
        "int_bit": PERM_KICK_MEMBERS,
    },
    "ban_members": {
        "flag": "ban_members",
        "label": "Ban Members",
        "bit": str(PERM_BAN_MEMBERS),
        "int_bit": PERM_BAN_MEMBERS,
    },
    "moderate_members": {
        "flag": "moderate_members",
        "label": "Timeout Members",
        "bit": str(PERM_MODERATE_MEMBERS),
        "int_bit": PERM_MODERATE_MEMBERS,
    },
    "manage_channels": {
        "flag": "manage_channels",
        "label": "Manage Channels",
        "bit": str(PERM_MANAGE_CHANNELS),
        "int_bit": PERM_MANAGE_CHANNELS,
    },
    "manage_guild": {
        "flag": "manage_guild",
        "label": "Manage Server",
        "bit": str(PERM_MANAGE_GUILD),
        "int_bit": PERM_MANAGE_GUILD,
    },
    "manage_messages": {
        "flag": "manage_messages",
        "label": "Manage Messages",
        "bit": str(PERM_MANAGE_MESSAGES),
        "int_bit": PERM_MANAGE_MESSAGES,
    },
}

# ── Revalidated 97-Slash-Command Eligibility Matrix ──────────────────────────
# Verified directly against cogs/*.py and main.py:
#   Category A (3) + Category B (44) + Category C (30) + Category D (5) + Category E (15) = 97.
# (/boost_warnchannel was registered in cogs/boost.py but missing from every
#  classification set, so it was reported as unclassified/locked to the
#  dashboard and refused by the access API. It enforces Administrator, so it
#  belongs in Category B.)

CATEGORY_A_EXCLUDED: frozenset[str] = frozenset({
    "backup_list",
    "backup_now",
    "dev_leave_guild",
})

CATEGORY_B_ADMIN_LOCKED: frozenset[str] = frozenset({
    "addcoins",
    "adddiamonds",
    "boost_setup",
    "boost_warnchannel",
    "boostcolor_add",
    "boostcolor_remove",
    "botprofile_view",
    "clearwarnings",
    "embed_delete_template",
    "event_create",
    "event_list",
    "level_reconcile",
    "level_test_reset",
    "lockdown",
    "minigames_setup",
    "minigames_spawn",
    "mission_create",
    "mission_list",
    "mission_remove",
    "mvp_force",
    "mvp_setup",
    "reactionrole_add",
    "reactionrole_create",
    "reactionrole_list",
    "reactionrole_remove",
    "removecoins",
    "removediamonds",
    "report_list",
    "report_setup",
    "resetleaderboard",
    "resetxp",
    "setlevel",
    "setxp",
    "ticket_setup",
    "twitch_list",
    "twitch_remove",
    "twitch_setup",
    "unlockdown",
    "welcome_setup",
    "welcome_test",
    "xp_rollback",
    "youtube_list",
    "youtube_remove",
    "youtube_setup",
})

CATEGORY_C_REQUIRED_PERMISSIONS: dict[str, tuple[str, ...]] = {
    # ban_members (3)
    "ban": ("ban_members",),
    "massban": ("ban_members",),
    "unban": ("ban_members",),
    # kick_members (1)
    "kick": ("kick_members",),
    # moderate_members (5)
    "modlogs": ("moderate_members",),
    "timeout": ("moderate_members",),
    "untimeout": ("moderate_members",),
    "warn": ("moderate_members",),
    "warnings": ("moderate_members",),
    # manage_channels (5)
    "lock": ("manage_channels",),
    "slowmode": ("manage_channels",),
    "ticket_add": ("manage_channels",),
    "ticket_remove": ("manage_channels",),
    "unlock": ("manage_channels",),
    # manage_guild (7)
    "schedule_cancel": ("manage_guild",),
    "schedule_list": ("manage_guild",),
    "schedule_message": ("manage_guild",),
    "trigger_add": ("manage_guild",),
    "trigger_list": ("manage_guild",),
    "trigger_remove": ("manage_guild",),
    "trigger_toggle": ("manage_guild",),
    # manage_messages (9)
    "embed_create": ("manage_messages",),
    "embed_edit": ("manage_messages",),
    "embed_field": ("manage_messages",),
    "embed_list": ("manage_messages",),
    "embed_send": ("manage_messages",),
    "purge": ("manage_messages",),
    "sticky_list": ("manage_messages",),
    "sticky_remove": ("manage_messages",),
    "sticky_set": ("manage_messages",),
}

CATEGORY_D_CAVEATS: dict[str, tuple[dict[str, str], ...]] = {
    "boostcolor": (
        {
            "code": "booster_and_bot_hierarchy_required",
            "severity": "info",
            "message": (
                "Making /boostcolor visible does not bypass booster tier eligibility "
                "or Nero's role-hierarchy requirement above the configured color roles."
            ),
        },
    ),
    "ticket_close": (
        {
            "code": "ticket_context_and_role_guard",
            "severity": "warning",
            "message": (
                "Only works inside an active ticket channel and still requires being the "
                "ticket creator, holding the configured support or category closer role, "
                "or having Manage Channels."
            ),
        },
    ),
    "trade_history": (
        {
            "code": "cross_member_trade_privacy",
            "severity": "warning",
            "message": (
                "Permitted callers can pass a member argument to inspect another member's "
                "recent trade counterparties, currency amounts, and traded items."
            ),
        },
    ),
    "balance": (
        {
            "code": "self_private_other_public_visibility",
            "severity": "info",
            "message": (
                "Running /balance without a member opens the caller's private ephemeral "
                "Wallet hub, whereas specifying another member posts a public balance embed "
                "in the channel."
            ),
        },
    ),
    "minigames_stats": (
        {
            "code": "internal_spawn_telemetry_disclosure",
            "severity": "info",
            "message": (
                "Discloses internal weekly minigame spawn counts, configured min/max range, "
                "remaining days, and today's computed spawn probability."
            ),
        },
    ),
}

CATEGORY_E_DELEGABLE: frozenset[str] = frozenset({
    "boostcolor_list",
    "boosters",
    "convert",
    "give",
    "inventory",
    "leaderboard",
    "level",
    "missions",
    "mvp_scores",
    "prestige",
    "rank",
    "richest",
    "streak",
    "trade",
    "wallet",
})

NON_SLASH_OR_RETIRED_COMMANDS: dict[str, str] = {
    "afk": "prefix_only",
    "sync": "prefix_only",
    "reload": "prefix_only",
    "daily": "retired",
    "shop": "retired",
    "Report Message": "context_menu",
}

# Import-time matrix integrity check (3 + 44 + 30 + 5 + 15 == 97, pairwise disjoint).
_MATRIX_SETS = (
    CATEGORY_A_EXCLUDED,
    CATEGORY_B_ADMIN_LOCKED,
    frozenset(CATEGORY_C_REQUIRED_PERMISSIONS.keys()),
    frozenset(CATEGORY_D_CAVEATS.keys()),
    CATEGORY_E_DELEGABLE,
)
assert [len(s) for s in _MATRIX_SETS] == [3, 44, 30, 5, 15], "Command matrix count mismatch"
assert len(set().union(*_MATRIX_SETS)) == 97, "Command matrix sets must be pairwise disjoint"


class CommandAccessValidationError(Exception):
    """Structured validation / authorization error before any Discord PUT."""

    def __init__(
        self,
        http_status: int,
        code: str,
        message: str,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = int(http_status)
        self.code = code
        self.message = message
        self.extra = dict(extra) if extra else {}


class DiscordCommandApiError(Exception):
    """Structured error from Discord Application Command / Guild REST endpoints."""

    def __init__(
        self,
        http_status: int,
        code: str,
        message: str,
        *,
        discord_code: int | None = None,
        retry_after: float | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = int(http_status)
        self.code = code
        self.message = message
        self.discord_code = discord_code
        self.retry_after = retry_after
        self.extra = dict(extra) if extra else {}


def parse_snowflake_str(raw: object) -> str | None:
    """Validate and canonicalize a Discord snowflake into a decimal string."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        if 0 < raw <= (1 << 63) - 1:
            return str(raw)
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text or not text.isascii() or not text.isdigit() or len(text) > 20:
            return None
        val = int(text)
        if 0 < val <= (1 << 63) - 1:
            return str(val)
    return None


def classify_slash_command(command_name: str, *, command_type: int = CHAT_INPUT_COMMAND_TYPE) -> dict[str, Any]:
    """Return authoritative eligibility metadata for ``command_name``.

    Unknown or newly registered commands fail closed (``configurable=False``).
    """
    clean = (command_name or "").strip()
    if command_type != CHAT_INPUT_COMMAND_TYPE:
        return {
            "command_name": clean,
            "category": "X",
            "policy_kind": "unsupported_type",
            "configurable": False,
            "allowed_modes": [],
            "locked_mode": None,
            "required_discord_permissions": [],
            "permission_note": None,
            "caveats": [],
            "non_slash_reason": "context_menu_or_unsupported",
        }

    if clean in NON_SLASH_OR_RETIRED_COMMANDS:
        return {
            "command_name": clean,
            "category": "X",
            "policy_kind": NON_SLASH_OR_RETIRED_COMMANDS[clean],
            "configurable": False,
            "allowed_modes": [],
            "locked_mode": None,
            "required_discord_permissions": [],
            "permission_note": None,
            "caveats": [],
            "non_slash_reason": NON_SLASH_OR_RETIRED_COMMANDS[clean],
        }

    if clean in CATEGORY_A_EXCLUDED:
        return {
            "command_name": clean,
            "category": "A",
            "policy_kind": "excluded",
            "configurable": False,
            "allowed_modes": [],
            "locked_mode": None,
            "required_discord_permissions": [],
            "permission_note": (
                "Permanently restricted to trusted bot owners/developers; "
                "per-guild access configuration is disabled."
            ),
            "caveats": [],
        }

    if clean in CATEGORY_B_ADMIN_LOCKED:
        adm = PERMISSION_METADATA["administrator"]
        return {
            "command_name": clean,
            "category": "B",
            "policy_kind": "admin_locked",
            "configurable": False,
            "allowed_modes": [],
            "locked_mode": ACCESS_MODE_ADMINISTRATORS,
            "required_discord_permissions": [
                {"flag": adm["flag"], "label": adm["label"], "bit": adm["bit"]}
            ],
            "permission_note": (
                "Enforces Discord Administrator at runtime and cannot be delegated "
                "to non-administrator roles."
            ),
            "caveats": [],
        }

    if clean in CATEGORY_C_REQUIRED_PERMISSIONS:
        flags = CATEGORY_C_REQUIRED_PERMISSIONS[clean]
        req_list = [
            {
                "flag": PERMISSION_METADATA[f]["flag"],
                "label": PERMISSION_METADATA[f]["label"],
                "bit": PERMISSION_METADATA[f]["bit"],
            }
            for f in flags
        ]
        labels = ", ".join(item["label"] for item in req_list)
        return {
            "command_name": clean,
            "category": "C",
            "policy_kind": "delegable_with_permissions",
            "configurable": True,
            "allowed_modes": list(VALID_ACCESS_MODES),
            "locked_mode": None,
            "required_discord_permissions": req_list,
            "permission_note": (
                f"Members must also hold the Discord '{labels}' permission at runtime. "
                "Granting command visibility does not grant Discord server permissions."
            ),
            "caveats": [],
        }

    if clean in CATEGORY_D_CAVEATS:
        return {
            "command_name": clean,
            "category": "D",
            "policy_kind": "delegable_with_caveats",
            "configurable": True,
            "allowed_modes": list(VALID_ACCESS_MODES),
            "locked_mode": None,
            "required_discord_permissions": [],
            "permission_note": None,
            "caveats": [dict(c) for c in CATEGORY_D_CAVEATS[clean]],
        }

    if clean in CATEGORY_E_DELEGABLE:
        return {
            "command_name": clean,
            "category": "E",
            "policy_kind": "delegable",
            "configurable": True,
            "allowed_modes": list(VALID_ACCESS_MODES),
            "locked_mode": None,
            "required_discord_permissions": [],
            "permission_note": None,
            "caveats": [],
        }

    # Fail-closed default for any unknown or newly registered command.
    return {
        "command_name": clean,
        "category": "U",
        "policy_kind": "unclassified_locked",
        "configurable": False,
        "allowed_modes": [],
        "locked_mode": None,
        "required_discord_permissions": [],
        "permission_note": (
            "Unclassified command — locked fail-closed until explicitly audited."
        ),
        "caveats": [],
    }


def validate_policy_request(
    guild_id: int,
    mode: object,
    role_ids: object = None,
) -> tuple[str, list[str]]:
    """Validate requested ``(mode, role_ids)`` before any Discord or SQLite call."""
    gid_str = parse_snowflake_str(guild_id)
    if not gid_str:
        raise CommandAccessValidationError(400, "invalid_guild_id", "Invalid guild ID.")

    if not isinstance(mode, str) or mode.strip() not in VALID_ACCESS_MODES:
        raise CommandAccessValidationError(
            400,
            "invalid_mode",
            "Invalid access mode. Expected 'everyone', 'administrators', or 'roles'.",
        )
    clean_mode = mode.strip()

    if clean_mode in (ACCESS_MODE_EVERYONE, ACCESS_MODE_ADMINISTRATORS):
        if role_ids is not None:
            if not isinstance(role_ids, list) or len(role_ids) > 0:
                raise CommandAccessValidationError(
                    400,
                    "unexpected_role_ids",
                    f"role_ids must be empty when mode is '{clean_mode}'.",
                )
        return clean_mode, []

    # mode == "roles"
    if not isinstance(role_ids, list):
        raise CommandAccessValidationError(
            400,
            "invalid_role_ids",
            "role_ids must be a JSON list of role snowflake IDs.",
        )
    if len(role_ids) == 0:
        raise CommandAccessValidationError(
            400,
            "empty_role_ids",
            "At least one role must be selected when mode is 'roles'.",
        )
    if len(role_ids) > MAX_SELECTED_ROLES:
        raise CommandAccessValidationError(
            400,
            "too_many_roles",
            f"A maximum of {MAX_SELECTED_ROLES} roles can be selected "
            f"(Discord enforces a {DISCORD_MAX_PERMISSION_OVERWRITES}-overwrite limit including @everyone).",
            extra={
                "max_roles": MAX_SELECTED_ROLES,
                "discord_overwrite_limit": DISCORD_MAX_PERMISSION_OVERWRITES,
            },
        )

    validated: list[str] = []
    seen: set[str] = set()
    invalid_items: list[str] = []
    duplicates: list[str] = []

    for raw_rid in role_ids:
        parsed = parse_snowflake_str(raw_rid)
        if parsed is None:
            invalid_items.append(str(raw_rid)[:40])
            continue
        if parsed == gid_str:
            raise CommandAccessValidationError(
                400,
                "everyone_role_forbidden",
                "The @everyone role cannot be included in selected roles; use mode='everyone' instead.",
            )
        if parsed in seen:
            if parsed not in duplicates:
                duplicates.append(parsed)
            continue
        seen.add(parsed)
        validated.append(parsed)

    if invalid_items:
        raise CommandAccessValidationError(
            400,
            "invalid_role_ids",
            "One or more role IDs are malformed.",
            extra={"invalid_role_ids": invalid_items},
        )
    if duplicates:
        raise CommandAccessValidationError(
            400,
            "duplicate_role_ids",
            "Duplicate role IDs are not allowed.",
            extra={"duplicate_role_ids": duplicates},
        )

    return clean_mode, validated


def build_discord_permissions_list(
    guild_id: int | str,
    mode: str,
    role_ids: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Build the exact Discord single-command ``permissions`` array for ``mode``."""
    gid_str = parse_snowflake_str(guild_id)
    if not gid_str:
        raise ValueError("Invalid guild_id for Discord permissions payload.")

    if mode == ACCESS_MODE_EVERYONE:
        return [{"id": gid_str, "type": PERM_TYPE_ROLE, "permission": True}]

    if mode == ACCESS_MODE_ADMINISTRATORS:
        return [{"id": gid_str, "type": PERM_TYPE_ROLE, "permission": False}]

    if mode == ACCESS_MODE_ROLES:
        rids = list(role_ids)
        if not (1 <= len(rids) <= MAX_SELECTED_ROLES):
            raise ValueError(f"roles mode requires 1..{MAX_SELECTED_ROLES} role IDs.")
        entries: list[dict[str, Any]] = [
            {"id": gid_str, "type": PERM_TYPE_ROLE, "permission": False}
        ]
        for rid in rids:
            parsed = parse_snowflake_str(rid)
            if not parsed or parsed == gid_str:
                raise ValueError("Invalid role ID in roles payload.")
            entries.append({"id": parsed, "type": PERM_TYPE_ROLE, "permission": True})
        return entries

    raise ValueError(f"Unsupported access mode: {mode!r}")


def normalize_permission_tuples(
    permissions_list: object,
) -> list[tuple[str, int, bool]] | None:
    """Normalize a Discord ``permissions`` list into sorted ``(id, type, permission)`` tuples.

    Returns ``None`` if the payload is malformed, exceeds Discord's 100-entry
    cap, or contains duplicate ``(id, type)`` targets.
    """
    if not isinstance(permissions_list, list):
        return None
    if len(permissions_list) > DISCORD_MAX_PERMISSION_OVERWRITES:
        return None

    seen_targets: set[tuple[str, int]] = set()
    normalized: list[tuple[str, int, bool]] = []
    for item in permissions_list:
        if not isinstance(item, dict):
            return None
        target_id = parse_snowflake_str(item.get("id"))
        raw_type = item.get("type")
        raw_perm = item.get("permission")
        if target_id is None:
            return None
        if isinstance(raw_type, bool) or not isinstance(raw_type, int):
            return None
        if raw_type not in (PERM_TYPE_ROLE, PERM_TYPE_USER, PERM_TYPE_CHANNEL):
            return None
        if not isinstance(raw_perm, bool):
            return None
        target_key = (target_id, raw_type)
        if target_key in seen_targets:
            return None
        seen_targets.add(target_key)
        normalized.append((target_id, raw_type, raw_perm))

    normalized.sort(key=lambda t: (t[1], int(t[0]), t[2]))
    return normalized


def _parse_discord_error_code(resp) -> int | None:
    try:
        body = resp.json()
    except Exception:
        return None
    if isinstance(body, dict):
        code = body.get("code")
        if not isinstance(code, bool) and isinstance(code, int):
            return code
    return None


def _parse_retry_after(resp) -> float:
    """Extract a positive Retry-After duration (seconds) without sleeping."""
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("retry_after") is not None:
            val = float(body["retry_after"])
            if math.isfinite(val) and val > 0:
                return round(val, 3)
    except Exception:
        pass

    hdr = resp.headers.get("Retry-After") if getattr(resp, "headers", None) else None
    if hdr is not None:
        try:
            val = float(str(hdr).strip())
            if math.isfinite(val) and val > 0:
                return round(val, 3)
        except (TypeError, ValueError):
            pass
    return 1.0


def _require_bot_token(bot_token: str | None = None) -> str:
    tok = (bot_token if bot_token is not None else os.getenv("DISCORD_TOKEN", "")).strip()
    if not tok:
        raise DiscordCommandApiError(
            503,
            "bot_token_unavailable",
            "Discord bot token is not configured on the server.",
        )
    return tok


def resolve_application_id(bot_token: str | None = None) -> str:
    """Resolve the Discord application ID from DISCORD_CLIENT_ID or Bot /users/@me."""
    env_cid = parse_snowflake_str(os.getenv("DISCORD_CLIENT_ID", ""))
    if env_cid:
        return env_cid
    tok = _require_bot_token(bot_token)
    bot_uid, err = resolve_bot_user_id(tok)
    parsed = parse_snowflake_str(bot_uid)
    if not parsed:
        raise DiscordCommandApiError(
            502,
            "application_id_unavailable",
            err or "Unable to resolve Discord application ID.",
        )
    return parsed


_GLOBAL_REFRESH_LOCK = threading.Lock()
_GLOBAL_REFRESH_LAST_AT: dict[str, float] = {}
_EXTERNAL_STAMP_LOCK = threading.Lock()
_LAST_SEEN_EXTERNAL_STAMP: dict[tuple[str, str], int] = {}


def _resolve_db_scope_hash(db_path: str | None = None) -> str:
    target = db_path
    if not target:
        import sys as _sys
        db_mod = _sys.modules.get("database")
        target = getattr(db_mod, "DB_PATH", None) if db_mod is not None else None
    if not target:
        try:
            from utils.db_config import DB_PATH as _cfg_db_path
            target = _cfg_db_path
        except Exception:
            target = "default_db"
    return hashlib.sha256(os.path.abspath(str(target)).encode("utf-8")).hexdigest()[:16]


def _external_perm_stamp_path(guild_id_str: str, db_path: str | None = None) -> str:
    scope_hash = _resolve_db_scope_hash(db_path)
    return os.path.join(
        tempfile.gettempdir(),
        f"nero_cmd_perm_inv_{scope_hash}_{guild_id_str}.stamp",
    )


def _read_external_perm_stamp_ns(guild_id_str: str, db_path: str | None = None) -> int | None:
    path = _external_perm_stamp_path(guild_id_str, db_path)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
        return int(raw) if raw.isdigit() else os.stat(path).st_mtime_ns
    except OSError:
        return None


def reset_global_registry_refresh_limiter() -> None:
    """Clear forced-refresh cooldown state (for deterministic test isolation)."""
    with _GLOBAL_REFRESH_LOCK:
        _GLOBAL_REFRESH_LAST_AT.clear()
    with _EXTERNAL_STAMP_LOCK:
        _LAST_SEEN_EXTERNAL_STAMP.clear()


def allow_global_registry_forced_refresh(
    bot_token: str | None = None,
    *,
    cooldown_seconds: float = GLOBAL_REGISTRY_REFRESH_COOLDOWN_SECONDS,
    now_monotonic: float | None = None,
) -> bool:
    """Throttle user-initiated ``?refresh=1`` evictions of the shared global command cache."""
    tok = (bot_token if bot_token is not None else os.getenv("DISCORD_TOKEN", "")).strip()
    key = hashlib.sha256(tok.encode("utf-8")).hexdigest()[:16] if tok else "default"
    now_val = time.monotonic() if now_monotonic is None else float(now_monotonic)
    with _GLOBAL_REFRESH_LOCK:
        last_at = _GLOBAL_REFRESH_LAST_AT.get(key)
        if last_at is not None and (now_val - last_at) < float(cooldown_seconds):
            return False
        _GLOBAL_REFRESH_LAST_AT[key] = now_val
        return True


def invalidate_global_slash_commands_cache(
    application_id: str,
    bot_token: str | None = None,
) -> None:
    tok = (bot_token if bot_token is not None else os.getenv("DISCORD_TOKEN", "")).strip()
    if not tok or not application_id:
        return
    get_or_load("app_commands", str(application_id), tok, lambda: (None, False), refresh=True)


def invalidate_guild_command_permissions_cache(
    guild_id: int | str,
    bot_token: str | None = None,
) -> None:
    tok = (bot_token if bot_token is not None else os.getenv("DISCORD_TOKEN", "")).strip()
    if not tok:
        return
    get_or_load("guild_cmd_perms", str(guild_id), tok, lambda: (None, False), refresh=True)


def record_external_guild_command_permissions_update(
    guild_id: int | str,
    bot_token: str | None = None,
    *,
    db_path: str | None = None,
) -> None:
    """Invalidate cached guild command permissions upon Gateway APPLICATION_COMMAND_PERMISSIONS_UPDATE.

    Invalidates in-process cache immediately and writes a tiny cross-process stamp in
    ``tempfile.gettempdir()`` so a co-hosted Dashboard process evicts any warm 20s cache
    on the next ``GET /api/commands/access`` without modifying ``command_access_policies``.
    """
    gid_str = parse_snowflake_str(guild_id)
    if not gid_str:
        return
    invalidate_guild_command_permissions_cache(gid_str, bot_token)
    stamp_path = _external_perm_stamp_path(gid_str, db_path)
    stamp_val = time.time_ns()
    try:
        tmp_path = f"{stamp_path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(str(stamp_val))
        os.replace(tmp_path, stamp_path)
    except OSError:
        pass


def fetch_global_slash_commands(
    bot_token: str | None = None,
    *,
    application_id: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Fetch global registered commands via ``GET /applications/{app_id}/commands`` (Bot token).

    Returns ``{"application_id": str, "slash_commands": list[dict], "excluded_non_slash": list[dict]}``.
    Only global ``CHAT_INPUT`` (``type == 1``) commands are included in ``slash_commands``.
    """
    tok = _require_bot_token(bot_token)
    app_id = parse_snowflake_str(application_id) or resolve_application_id(tok)

    def _loader() -> tuple[tuple[dict[str, Any] | None, DiscordCommandApiError | None], bool]:
        try:
            resp = _req.get(
                f"{DISCORD_API}/applications/{app_id}/commands",
                headers={"Authorization": f"Bot {tok}"},
                timeout=10,
            )
        except _req.RequestException as exc:
            return (
                None,
                DiscordCommandApiError(
                    502,
                    "discord_network_error",
                    f"Network error contacting Discord command registry ({type(exc).__name__}).",
                ),
            ), False

        if resp.status_code == 429:
            ra = _parse_retry_after(resp)
            return (
                None,
                DiscordCommandApiError(
                    429,
                    "rate_limited",
                    "Discord rate-limited command registry lookup. Retry shortly.",
                    retry_after=ra,
                ),
            ), False

        if resp.status_code != 200:
            d_code = _parse_discord_error_code(resp)
            status_out = 502 if resp.status_code >= 500 else resp.status_code
            return (
                None,
                DiscordCommandApiError(
                    status_out,
                    "discord_registry_error",
                    f"Discord returned HTTP {resp.status_code} fetching registered commands.",
                    discord_code=d_code,
                ),
            ), False

        try:
            payload = resp.json()
        except ValueError:
            return (
                None,
                DiscordCommandApiError(
                    502,
                    "discord_malformed_response",
                    "Malformed JSON from Discord command registry.",
                ),
            ), False

        if not isinstance(payload, list):
            return (
                None,
                DiscordCommandApiError(
                    502,
                    "discord_malformed_response",
                    "Unexpected Discord command registry payload shape.",
                ),
            ), False

        slash_cmds: list[dict[str, Any]] = []
        non_slash: list[dict[str, Any]] = []
        for entry in payload:
            if not isinstance(entry, dict):
                return (
                    None,
                    DiscordCommandApiError(
                        502,
                        "discord_malformed_response",
                        "Malformed command entry in Discord command registry.",
                    ),
                ), False
            cid = parse_snowflake_str(entry.get("id"))
            cname = entry.get("name")
            raw_type = entry.get("type", CHAT_INPUT_COMMAND_TYPE)
            if not cid or not isinstance(cname, str) or not cname.strip():
                return (
                    None,
                    DiscordCommandApiError(
                        502,
                        "discord_malformed_response",
                        "Discord command entry missing valid id or name.",
                    ),
                ), False
            if isinstance(raw_type, bool) or not isinstance(raw_type, int):
                return (
                    None,
                    DiscordCommandApiError(
                        502,
                        "discord_malformed_response",
                        "Discord command entry has invalid command type.",
                    ),
                ), False

            raw_dmp = entry.get("default_member_permissions")
            if raw_dmp is not None:
                dmp_str = str(raw_dmp).strip()
                if not dmp_str.isascii() or not dmp_str.isdigit():
                    return (
                        None,
                        DiscordCommandApiError(
                            502,
                            "discord_malformed_response",
                            "Discord command entry has invalid default_member_permissions.",
                        ),
                    ), False
            else:
                dmp_str = None

            if raw_type == CHAT_INPUT_COMMAND_TYPE and entry.get("guild_id") is None:
                slash_cmds.append({
                    "id": cid,
                    "name": cname.strip(),
                    "description": str(entry.get("description") or ""),
                    "type": CHAT_INPUT_COMMAND_TYPE,
                    "default_member_permissions": dmp_str,
                    "version": str(entry["version"]) if entry.get("version") is not None else None,
                })
            else:
                non_slash.append({
                    "id": cid,
                    "name": cname.strip(),
                    "type": raw_type,
                })

        slash_cmds.sort(key=lambda c: c["name"])
        return (
            {
                "application_id": app_id,
                "slash_commands": slash_cmds,
                "excluded_non_slash": non_slash,
            },
            None,
        ), True

    result, err = get_or_load("app_commands", app_id, tok, _loader, refresh=refresh)
    if err is not None:
        raise err
    assert result is not None
    return result


def fetch_guild_command_permissions(
    guild_id: int,
    bot_token: str | None = None,
    *,
    application_id: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Fetch guild-wide command permission overrides (Bot token).

    Distinguishes:
    - ``application_overrides``: entry with ``id == application_id``
    - ``command_overrides``: ``{command_id: list[dict]}`` for entries with ``id != application_id``

    Handles ``404`` with Discord code ``10066`` (no custom overrides) as empty defaults.
    """
    gid_str = parse_snowflake_str(guild_id)
    if not gid_str:
        raise CommandAccessValidationError(400, "invalid_guild_id", "Invalid guild ID.")
    tok = _require_bot_token(bot_token)
    app_id = parse_snowflake_str(application_id) or resolve_application_id(tok)

    effective_refresh = bool(refresh)
    stamp_ns = _read_external_perm_stamp_ns(gid_str)
    if stamp_ns is not None:
        stamp_key = (_resolve_db_scope_hash(), gid_str)
        with _EXTERNAL_STAMP_LOCK:
            if _LAST_SEEN_EXTERNAL_STAMP.get(stamp_key) != stamp_ns:
                _LAST_SEEN_EXTERNAL_STAMP[stamp_key] = stamp_ns
                effective_refresh = True

    def _loader() -> tuple[tuple[dict[str, Any] | None, DiscordCommandApiError | None], bool]:
        try:
            resp = _req.get(
                f"{DISCORD_API}/applications/{app_id}/guilds/{gid_str}/commands/permissions",
                headers={"Authorization": f"Bot {tok}"},
                timeout=10,
            )
        except _req.RequestException as exc:
            return (
                None,
                DiscordCommandApiError(
                    502,
                    "discord_network_error",
                    f"Network error reading guild command permissions ({type(exc).__name__}).",
                ),
            ), False

        if resp.status_code == 429:
            ra = _parse_retry_after(resp)
            return (
                None,
                DiscordCommandApiError(
                    429,
                    "rate_limited",
                    "Discord rate-limited guild command permissions lookup.",
                    retry_after=ra,
                ),
            ), False

        if resp.status_code == 404:
            d_code = _parse_discord_error_code(resp)
            if d_code == 10066:
                return (
                    {
                        "application_id": app_id,
                        "guild_id": gid_str,
                        "application_overrides": [],
                        "command_overrides": {},
                    },
                    None,
                ), True
            return (
                None,
                DiscordCommandApiError(
                    404,
                    "discord_guild_or_app_not_found",
                    "Discord guild or application permissions endpoint returned 404.",
                    discord_code=d_code,
                ),
            ), False

        if resp.status_code != 200:
            d_code = _parse_discord_error_code(resp)
            status_out = 502 if resp.status_code >= 500 else resp.status_code
            return (
                None,
                DiscordCommandApiError(
                    status_out,
                    "discord_permissions_read_error",
                    f"Discord returned HTTP {resp.status_code} reading command permissions.",
                    discord_code=d_code,
                ),
            ), False

        try:
            payload = resp.json()
        except ValueError:
            return (
                None,
                DiscordCommandApiError(
                    502,
                    "discord_malformed_response",
                    "Malformed JSON reading guild command permissions.",
                ),
            ), False

        if not isinstance(payload, list):
            return (
                None,
                DiscordCommandApiError(
                    502,
                    "discord_malformed_response",
                    "Unexpected guild command permissions payload shape.",
                ),
            ), False

        app_overrides: list[dict[str, Any]] = []
        cmd_overrides: dict[str, list[dict[str, Any]]] = {}

        for entry in payload:
            if not isinstance(entry, dict):
                return (
                    None,
                    DiscordCommandApiError(
                        502,
                        "discord_malformed_response",
                        "Malformed guild command permission object.",
                    ),
                ), False
            entry_id = parse_snowflake_str(entry.get("id"))
            perms_raw = entry.get("permissions", [])
            norm = normalize_permission_tuples(perms_raw)
            if entry_id is None or norm is None:
                return (
                    None,
                    DiscordCommandApiError(
                        502,
                        "discord_malformed_response",
                        "Malformed permission tuple in guild command permissions.",
                    ),
                ), False
            canonical_list = [
                {"id": tid, "type": ttype, "permission": tperm}
                for (tid, ttype, tperm) in norm
            ]
            if entry_id == app_id:
                app_overrides = canonical_list
            else:
                cmd_overrides[entry_id] = canonical_list

        return (
            {
                "application_id": app_id,
                "guild_id": gid_str,
                "application_overrides": app_overrides,
                "command_overrides": cmd_overrides,
            },
            None,
        ), True

    result, err = get_or_load("guild_cmd_perms", gid_str, tok, _loader, refresh=effective_refresh)
    if err is not None:
        raise err
    assert result is not None
    return result


def fetch_live_guild_auth_snapshot(
    guild_id: int,
    acting_user_id: int,
    bot_token: str | None = None,
) -> dict[str, Any]:
    """Fetch fresh live guild metadata, roles, and acting user's member object (Bot token).

    Intentionally uncached so write preflight always validates live membership,
    live guild ownership, live role existence, and live user role hierarchy.
    """
    gid_str = parse_snowflake_str(guild_id)
    uid_str = parse_snowflake_str(acting_user_id)
    if not gid_str or not uid_str:
        raise CommandAccessValidationError(400, "invalid_context", "Invalid guild or user ID.")

    tok = _require_bot_token(bot_token)
    headers = {"Authorization": f"Bot {tok}"}

    # 1. Fetch live guild object (owner_id + roles if included)
    try:
        g_resp = _req.get(f"{DISCORD_API}/guilds/{gid_str}", headers=headers, timeout=8)
    except _req.RequestException as exc:
        raise DiscordCommandApiError(
            502,
            "discord_network_error",
            f"Network error fetching live Discord server state ({type(exc).__name__}).",
        ) from exc

    if g_resp.status_code == 429:
        raise DiscordCommandApiError(
            429,
            "rate_limited",
            "Discord rate-limited server inspection.",
            retry_after=_parse_retry_after(g_resp),
        )
    if g_resp.status_code != 200:
        d_code = _parse_discord_error_code(g_resp)
        status_out = 502 if g_resp.status_code >= 500 else g_resp.status_code
        raise DiscordCommandApiError(
            status_out,
            "discord_guild_fetch_failed",
            f"Discord returned HTTP {g_resp.status_code} fetching server metadata.",
            discord_code=d_code,
        )

    try:
        guild_obj = g_resp.json()
    except ValueError as exc:
        raise DiscordCommandApiError(
            502, "discord_malformed_response", "Malformed guild JSON from Discord."
        ) from exc

    if not isinstance(guild_obj, dict):
        raise DiscordCommandApiError(
            502, "discord_malformed_response", "Unexpected guild payload from Discord."
        )
    owner_id = parse_snowflake_str(guild_obj.get("owner_id"))
    if not owner_id:
        raise DiscordCommandApiError(
            502, "discord_malformed_response", "Discord guild payload missing valid owner_id."
        )

    roles = guild_obj.get("roles")
    if not isinstance(roles, list):
        try:
            r_resp = _req.get(f"{DISCORD_API}/guilds/{gid_str}/roles", headers=headers, timeout=8)
        except _req.RequestException as exc:
            raise DiscordCommandApiError(
                502,
                "discord_network_error",
                f"Network error fetching server roles ({type(exc).__name__}).",
            ) from exc
        if r_resp.status_code == 429:
            raise DiscordCommandApiError(
                429,
                "rate_limited",
                "Discord rate-limited server roles lookup.",
                retry_after=_parse_retry_after(r_resp),
            )
        if r_resp.status_code != 200:
            status_out = 502 if r_resp.status_code >= 500 else r_resp.status_code
            raise DiscordCommandApiError(
                status_out,
                "discord_roles_fetch_failed",
                f"Discord returned HTTP {r_resp.status_code} fetching server roles.",
                discord_code=_parse_discord_error_code(r_resp),
            )
        try:
            roles = r_resp.json()
        except ValueError as exc:
            raise DiscordCommandApiError(
                502, "discord_malformed_response", "Malformed roles JSON from Discord."
            ) from exc

    if not isinstance(roles, list):
        raise DiscordCommandApiError(
            502, "discord_malformed_response", "Invalid server roles list from Discord."
        )

    role_map: dict[str, dict[str, Any]] = {}
    for r in roles:
        if not isinstance(r, dict):
            raise DiscordCommandApiError(
                502, "discord_malformed_response", "Malformed role entry from Discord."
            )
        rid = parse_snowflake_str(r.get("id"))
        if not rid:
            raise DiscordCommandApiError(
                502, "discord_malformed_response", "Discord role entry missing valid id."
            )
        role_map[rid] = r

    # 2. Fetch acting Discord user's live guild member object
    try:
        m_resp = _req.get(
            f"{DISCORD_API}/guilds/{gid_str}/members/{uid_str}",
            headers=headers,
            timeout=8,
        )
    except _req.RequestException as exc:
        raise DiscordCommandApiError(
            502,
            "discord_network_error",
            f"Network error verifying your Discord server membership ({type(exc).__name__}).",
        ) from exc

    if m_resp.status_code == 429:
        raise DiscordCommandApiError(
            429,
            "rate_limited",
            "Discord rate-limited member verification.",
            retry_after=_parse_retry_after(m_resp),
        )
    if m_resp.status_code == 404:
        d_code = _parse_discord_error_code(m_resp)
        if d_code == 10007 or d_code is None:
            raise CommandAccessValidationError(
                403,
                "discord_not_guild_member",
                "You must be a current member of this Discord server to configure command access.",
            )
        raise DiscordCommandApiError(
            404,
            "discord_member_lookup_404",
            "Discord server not found during member verification.",
            discord_code=d_code,
        )
    if m_resp.status_code != 200:
        status_out = 502 if m_resp.status_code >= 500 else m_resp.status_code
        raise DiscordCommandApiError(
            status_out,
            "discord_member_fetch_failed",
            f"Discord returned HTTP {m_resp.status_code} verifying your server membership.",
            discord_code=_parse_discord_error_code(m_resp),
        )

    try:
        member_obj = m_resp.json()
    except ValueError as exc:
        raise DiscordCommandApiError(
            502, "discord_malformed_response", "Malformed member JSON from Discord."
        ) from exc

    if not isinstance(member_obj, dict) or not isinstance(member_obj.get("roles", []), list):
        raise DiscordCommandApiError(
            502, "discord_malformed_response", "Invalid member payload from Discord."
        )

    return {
        "guild_id": gid_str,
        "owner_id": owner_id,
        "roles": roles,
        "role_map": role_map,
        "member": member_obj,
    }


def _role_hierarchy_key(role_obj: dict[str, Any], guild_id_str: str) -> tuple[int, int, int]:
    """Discord role hierarchy ordering: @everyone lowest, then higher position, then older/smaller ID."""
    rid_str = str(role_obj["id"])
    if rid_str == guild_id_str:
        return (0, 0, 0)
    try:
        pos = int(role_obj.get("position", 0))
    except (TypeError, ValueError):
        pos = 0
    return (1, pos, -int(rid_str))


def _is_member_timed_out(
    member_obj: dict[str, Any] | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True if ``member_obj`` carries an active or unverifiable timeout timestamp.

    Fails closed (returns True) on non-string, naive, or malformed non-null values so
    a corrupted ``communication_disabled_until`` cannot let a timed-out member pass preflight.
    """
    if not isinstance(member_obj, dict):
        return False
    raw_until = member_obj.get("communication_disabled_until")
    if raw_until is None:
        return False
    if not isinstance(raw_until, str):
        return True
    txt = raw_until.strip()
    if not txt:
        return True
    if txt.endswith(("Z", "z")):
        txt = txt[:-1] + "+00:00"
    try:
        until_dt = datetime.fromisoformat(txt)
    except ValueError:
        return True
    if until_dt.tzinfo is None:
        return True
    ref_now = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    return until_dt.astimezone(timezone.utc) > ref_now


def compute_member_guild_permissions(
    guild_id_str: str,
    owner_id_str: str,
    user_id_str: str,
    member_role_ids: set[str],
    role_map: dict[str, dict[str, Any]],
    *,
    member_obj: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> int:
    """Compute a guild member's guild-level permission bitmask strictly from live guild roles.

    Never reads channel-scoped ``member["permissions"]``. Applies Discord's official
    timeout masking (retaining only ``VIEW_CHANNEL | READ_MESSAGE_HISTORY``) to
    non-Administrator, non-Owner members when ``communication_disabled_until`` is active.
    """
    perms = 0
    everyone_role = role_map.get(guild_id_str)
    if everyone_role and everyone_role.get("permissions") is not None:
        try:
            perms |= int(str(everyone_role["permissions"]))
        except (TypeError, ValueError):
            pass

    for rid in member_role_ids:
        r_obj = role_map.get(rid)
        if r_obj and r_obj.get("permissions") is not None:
            try:
                perms |= int(str(r_obj["permissions"]))
            except (TypeError, ValueError):
                pass

    if user_id_str == owner_id_str or (perms & PERM_ADMINISTRATOR):
        perms |= PERM_ADMINISTRATOR
        return perms

    if member_obj is not None and _is_member_timed_out(member_obj, now=now):
        perms &= TIMEOUT_RETAINED_PERMS_MASK
    return perms


def _merge_effective_overrides(
    application_overrides: Iterable[dict[str, Any]],
    command_overrides: Iterable[dict[str, Any]],
) -> dict[tuple[str, int], bool]:
    """Merge app-level and command-level overrides, giving command-level precedence per ``(id, type)``."""
    merged: dict[tuple[str, int], bool] = {}
    for ov in application_overrides:
        merged[(str(ov["id"]), int(ov["type"]))] = bool(ov["permission"])
    for ov in command_overrides:
        merged[(str(ov["id"]), int(ov["type"]))] = bool(ov["permission"])
    return merged


def can_discord_member_use_command(
    *,
    guild_id_str: str,
    user_id_str: str,
    member_role_ids: set[str],
    user_guild_perms: int,
    is_guild_owner: bool,
    command_obj: dict[str, Any],
    application_overrides: list[dict[str, Any]],
    command_overrides: list[dict[str, Any]],
) -> bool:
    """Evaluate whether Discord currently allows this member to invoke ``command_obj``."""
    if is_guild_owner or bool(user_guild_perms & PERM_ADMINISTRATOR):
        return True

    raw_dmp = command_obj.get("default_member_permissions")
    if raw_dmp is None:
        allowed = True
    else:
        dmp_int = int(str(raw_dmp))
        if dmp_int == 0:
            allowed = False
        else:
            allowed = (user_guild_perms & dmp_int) == dmp_int

    effective_by_target = _merge_effective_overrides(application_overrides, command_overrides)

    # 1. Effective @everyone rule
    everyone_key = (guild_id_str, PERM_TYPE_ROLE)
    if everyone_key in effective_by_target:
        allowed = effective_by_target[everyone_key]

    # 2. Effective member role rules (allow beats deny across a member's roles)
    role_allows = False
    role_denies = False
    for rid in member_role_ids:
        if rid == guild_id_str:
            continue
        r_key = (rid, PERM_TYPE_ROLE)
        if r_key in effective_by_target:
            if effective_by_target[r_key]:
                role_allows = True
            else:
                role_denies = True
    if role_allows:
        allowed = True
    elif role_denies:
        allowed = False

    # 3. Effective user-specific rule
    user_key = (user_id_str, PERM_TYPE_USER)
    if user_key in effective_by_target:
        allowed = effective_by_target[user_key]

    # 4. Effective channel availability across combined app + command channel rules
    all_channels_sentinel = str(int(guild_id_str) - 1)
    eff_channels = {
        cid: perm
        for (cid, ttype), perm in effective_by_target.items()
        if ttype == PERM_TYPE_CHANNEL
    }
    all_ch_allowed = eff_channels.get(all_channels_sentinel, True)
    any_specific_ch_allowed = any(
        perm for cid, perm in eff_channels.items() if cid != all_channels_sentinel
    )
    if not all_ch_allowed and not any_specific_ch_allowed:
        return False

    return allowed


def evaluate_discord_user_command_authority(
    *,
    guild_snapshot: dict[str, Any],
    acting_user_id: int,
    selected_role_ids: Iterable[str],
    existing_command_overrides: list[dict[str, Any]],
    command_obj: dict[str, Any],
    application_overrides: list[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Enforce live Discord user authorization, role existence, role hierarchy, and command usability.

    Evaluated strictly against the authenticating Discord user — NEVER Nero's bot role.
    """
    gid_str = str(guild_snapshot["guild_id"])
    owner_id_str = str(guild_snapshot["owner_id"])
    uid_str = str(int(acting_user_id))
    role_map: dict[str, dict[str, Any]] = guild_snapshot["role_map"]
    member_obj: dict[str, Any] = guild_snapshot["member"]

    member_role_ids: set[str] = set()
    for raw_r in member_obj.get("roles", []):
        parsed_r = parse_snowflake_str(raw_r)
        if parsed_r and parsed_r in role_map:
            member_role_ids.add(parsed_r)

    is_guild_owner = (uid_str == owner_id_str)
    is_timed_out = _is_member_timed_out(member_obj, now=now)
    user_perms = compute_member_guild_permissions(
        gid_str,
        owner_id_str,
        uid_str,
        member_role_ids,
        role_map,
        member_obj=member_obj,
        now=now,
    )

    is_discord_admin = is_guild_owner or bool(user_perms & PERM_ADMINISTRATOR)
    has_manage_perms = bool(
        (user_perms & PERM_MANAGE_GUILD) and (user_perms & PERM_MANAGE_ROLES)
    )

    if not (is_guild_owner or is_discord_admin or has_manage_perms):
        extra_meta = {"timed_out": True} if is_timed_out else None
        raise CommandAccessValidationError(
            403,
            "discord_insufficient_permissions",
            (
                "Your Discord account is currently timed out in this server, which "
                "temporarily suspends Manage Server and Manage Roles permissions."
                if is_timed_out
                else "Discord requires Server Owner, Administrator, or both Manage Server "
                "and Manage Roles permissions to edit command access."
            ),
            extra=extra_meta,
        )

    # Verify every requested role still exists in the guild right now.
    req_roles = list(selected_role_ids)
    missing_roles = [rid for rid in req_roles if rid not in role_map]
    if missing_roles:
        raise CommandAccessValidationError(
            400,
            "deleted_or_unknown_role",
            "One or more selected roles no longer exist on this Discord server.",
            extra={"deleted_role_ids": missing_roles},
        )

    # Non-Administrator users can only modify commands Discord currently permits them to run,
    # and must hold Discord authority to manage any existing channel/user resources being replaced.
    if not is_discord_admin:
        usable = can_discord_member_use_command(
            guild_id_str=gid_str,
            user_id_str=uid_str,
            member_role_ids=member_role_ids,
            user_guild_perms=user_perms,
            is_guild_owner=is_guild_owner,
            command_obj=command_obj,
            application_overrides=application_overrides,
            command_overrides=existing_command_overrides,
        )
        if not usable:
            cmd_name = command_obj.get("name", "this command")
            raise CommandAccessValidationError(
                403,
                "command_not_usable_by_actor",
                f"You cannot currently use /{cmd_name} in Discord. A Server Owner or "
                "Discord Administrator must perform the initial access grant before "
                "delegated managers can modify it.",
            )

        existing_channel_ids = [
            str(ov["id"])
            for ov in existing_command_overrides
            if int(ov["type"]) == PERM_TYPE_CHANNEL
        ]
        if existing_channel_ids and not bool(user_perms & PERM_MANAGE_CHANNELS):
            raise CommandAccessValidationError(
                403,
                "missing_manage_channels_permission",
                "Replacing existing channel-specific command overrides requires the "
                "Manage Channels permission in Discord.",
                extra={"existing_channel_override_ids": existing_channel_ids},
            )

        existing_user_ids = [
            str(ov["id"])
            for ov in existing_command_overrides
            if int(ov["type"]) == PERM_TYPE_USER
        ]
        if existing_user_ids:
            # Discord's official specification does not define a non-Administrator
            # permission bit that delegates user-target command permission overwrites;
            # fail closed unless the actor is Guild Owner or Discord Administrator.
            raise CommandAccessValidationError(
                403,
                "user_override_replace_requires_admin",
                "Replacing existing user-specific command overrides requires Server Owner "
                "or Discord Administrator authority.",
                extra={"existing_user_override_ids": existing_user_ids},
            )

    # Role hierarchy check relative to the authenticating Discord user (Guild Owner bypasses).
    if not is_guild_owner:
        user_role_objs = [role_map[rid] for rid in member_role_ids if rid in role_map]
        user_top_key = (
            max((_role_hierarchy_key(r, gid_str) for r in user_role_objs))
            if user_role_objs
            else (0, 0, 0)
        )

        # Check every role being added/retained in the new policy AND every existing
        # command-level non-@everyone role being removed or modified.
        existing_role_map: dict[str, bool] = {
            ov["id"]: bool(ov["permission"])
            for ov in existing_command_overrides
            if ov["type"] == PERM_TYPE_ROLE and ov["id"] != gid_str
        }
        new_role_set = set(req_roles)
        old_allowed_set = {rid for rid, p in existing_role_map.items() if p}
        old_denied_set = {rid for rid, p in existing_role_map.items() if not p}

        added_roles = new_role_set - old_allowed_set
        removed_roles = (old_allowed_set - new_role_set) | old_denied_set
        roles_to_check = (new_role_set | added_roles | removed_roles) & set(role_map.keys())

        violating_roles: list[str] = []
        for rid in sorted(roles_to_check, key=int):
            target_key = _role_hierarchy_key(role_map[rid], gid_str)
            if target_key >= user_top_key:
                violating_roles.append(rid)

        if violating_roles:
            raise CommandAccessValidationError(
                403,
                "role_hierarchy_violation",
                "Your highest Discord role must be strictly above every role being "
                "added to or removed from this command's permissions.",
                extra={"violating_role_ids": violating_roles},
            )

    return {
        "is_guild_owner": is_guild_owner,
        "is_discord_admin": is_discord_admin,
        "has_manage_perms": has_manage_perms,
    }


def evaluate_effective_command_access(
    guild_id: int | str,
    *,
    default_member_permissions: str | None = None,
    application_overrides: Iterable[dict[str, Any]] = (),
    command_overrides: Iterable[dict[str, Any]] = (),
    required_discord_permissions: Iterable[Any] = (),
    configurable: bool = True,
) -> dict[str, Any]:
    """Evaluate effective command-level vs application-level overrides and unconditional access.

    Applies Discord's per-target command-level precedence over application-level rules so:
    - An application-level restriction explicitly overridden at command level is NOT
      reported as an inherited restriction on that command.
    - ``effective_access_unconditional`` is True ONLY when ``@everyone`` is effectively
      permitted (accounting for ``default_member_permissions``), no effective role/user
      denials remain, all channels are effectively allowed, and no additional runtime
      permission gates restrict execution.
    """
    gid_str = str(guild_id)
    all_channels_sentinel = str(int(gid_str) - 1)
    app_list = list(application_overrides)
    cmd_list = list(command_overrides)

    cmd_by_target: dict[tuple[str, int], bool] = {
        (str(ov["id"]), int(ov["type"])): bool(ov["permission"])
        for ov in cmd_list
    }
    app_by_target: dict[tuple[str, int], bool] = {
        (str(ov["id"]), int(ov["type"])): bool(ov["permission"])
        for ov in app_list
    }
    eff_by_target: dict[tuple[str, int], bool] = {**app_by_target, **cmd_by_target}

    app_all_ch_denied = app_by_target.get((all_channels_sentinel, PERM_TYPE_CHANNEL)) is False
    cmd_all_ch_allowed = cmd_by_target.get((all_channels_sentinel, PERM_TYPE_CHANNEL)) is True

    inherited_restrictions: list[dict[str, Any]] = []
    for ov in app_list:
        tid = str(ov["id"])
        ttype = int(ov["type"])
        tperm = bool(ov["permission"])
        key = (tid, ttype)

        if ttype == PERM_TYPE_ROLE:
            if tid == gid_str:
                if not tperm and key not in cmd_by_target:
                    inherited_restrictions.append({
                        "id": tid,
                        "type": PERM_TYPE_ROLE,
                        "permission": False,
                        "kind": "everyone_denied",
                    })
            else:
                if not tperm and key not in cmd_by_target:
                    inherited_restrictions.append({
                        "id": tid,
                        "type": PERM_TYPE_ROLE,
                        "permission": False,
                        "kind": "role_denied",
                    })
        elif ttype == PERM_TYPE_USER:
            if not tperm and key not in cmd_by_target:
                inherited_restrictions.append({
                    "id": tid,
                    "type": PERM_TYPE_USER,
                    "permission": False,
                    "kind": "user_denied",
                })
        elif ttype == PERM_TYPE_CHANNEL:
            if tid == all_channels_sentinel:
                if not tperm and not cmd_all_ch_allowed:
                    inherited_restrictions.append({
                        "id": tid,
                        "type": PERM_TYPE_CHANNEL,
                        "permission": False,
                        "kind": "all_channels_denied",
                    })
            elif not tperm:
                if key not in cmd_by_target:
                    inherited_restrictions.append({
                        "id": tid,
                        "type": PERM_TYPE_CHANNEL,
                        "permission": False,
                        "kind": "channel_denied",
                    })
            else:
                # Specific channel allow at app level is only part of a channel allowlist
                # restriction when All Channels is effectively denied and not overridden.
                if app_all_ch_denied and not cmd_all_ch_allowed and key not in cmd_by_target:
                    inherited_restrictions.append({
                        "id": tid,
                        "type": PERM_TYPE_CHANNEL,
                        "permission": True,
                        "kind": "channel_allowed",
                    })

    reasons: list[str] = []

    if not configurable:
        reasons.append("command_not_configurable")

    if list(required_discord_permissions):
        reasons.append("required_discord_permissions")

    # Effective @everyone / default_member_permissions check
    dmp_str = None if default_member_permissions is None else str(default_member_permissions).strip()
    everyone_key = (gid_str, PERM_TYPE_ROLE)
    if dmp_str is None:
        eff_everyone_allowed = True
    elif dmp_str == "0":
        eff_everyone_allowed = False
    else:
        # Non-zero default_member_permissions bitmask requires guild permissions unless
        # explicitly evaluated conservatively as restricted.
        eff_everyone_allowed = False
        reasons.append("default_member_permissions_bitmask")

    if everyone_key in eff_by_target:
        eff_everyone_allowed = eff_by_target[everyone_key]

    if not eff_everyone_allowed:
        if cmd_by_target.get(everyone_key) is False:
            reasons.append("command_everyone_denied")
        elif app_by_target.get(everyone_key) is False and everyone_key not in cmd_by_target:
            reasons.append("inherited_everyone_denied")
        elif "default_member_permissions_bitmask" not in reasons:
            reasons.append("default_member_permissions_restricted")

    # Effective non-@everyone role denials
    if any(
        (not perm)
        for (tid, ttype), perm in eff_by_target.items()
        if ttype == PERM_TYPE_ROLE and tid != gid_str
    ):
        reasons.append("role_denied")

    # Effective user denials
    if any(
        (not perm)
        for (_, ttype), perm in eff_by_target.items()
        if ttype == PERM_TYPE_USER
    ):
        reasons.append("user_denied")

    # Effective channel restrictions
    eff_channels = {
        tid: perm
        for (tid, ttype), perm in eff_by_target.items()
        if ttype == PERM_TYPE_CHANNEL
    }
    eff_all_ch_allowed = eff_channels.get(all_channels_sentinel, True)
    specific_ch_allows = [
        tid for tid, perm in eff_channels.items()
        if tid != all_channels_sentinel and perm
    ]
    specific_ch_denies = [
        tid for tid, perm in eff_channels.items()
        if tid != all_channels_sentinel and not perm
    ]
    if not eff_all_ch_allowed:
        if not specific_ch_allows:
            reasons.append("all_channels_blocked")
        else:
            reasons.append("channel_allowlist_restricted")
    elif specific_ch_denies:
        reasons.append("channel_denied")

    return {
        "inherited_restrictions": inherited_restrictions,
        "has_inherited_restrictions": bool(inherited_restrictions),
        "effective_access_unconditional": len(reasons) == 0,
        "effective_restriction_reasons": reasons,
    }


def analyze_application_level_overrides(
    guild_id: int | str,
    application_overrides: list[dict[str, Any]],
    *,
    command_overrides: Iterable[dict[str, Any]] = (),
    default_member_permissions: str | None = None,
    required_discord_permissions: Iterable[Any] = (),
    configurable: bool = True,
    target_mode: str | None = None,
    selected_role_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Analyze app-level (``id == application_id``) overrides for conflicts & inherited restrictions."""
    gid_str = str(guild_id)
    selected_set = set(selected_role_ids)
    cmd_list = list(command_overrides)
    cmd_by_target = {
        (str(ov["id"]), int(ov["type"])): bool(ov["permission"])
        for ov in cmd_list
    }

    widening_role_ids: list[str] = []
    widening_user_ids: list[str] = []

    for ov in application_overrides:
        tid = str(ov["id"])
        ttype = int(ov["type"])
        tperm = bool(ov["permission"])
        if ttype == PERM_TYPE_ROLE and tid != gid_str and tperm:
            if cmd_by_target.get((tid, PERM_TYPE_ROLE)) is not False:
                widening_role_ids.append(tid)
        elif ttype == PERM_TYPE_USER and tperm:
            if cmd_by_target.get((tid, PERM_TYPE_USER)) is not False:
                widening_user_ids.append(tid)

    effective_eval = evaluate_effective_command_access(
        gid_str,
        default_member_permissions=default_member_permissions,
        application_overrides=application_overrides,
        command_overrides=cmd_list,
        required_discord_permissions=required_discord_permissions,
        configurable=configurable,
    )

    conflicting_role_ids: list[str] = []
    conflicting_user_ids: list[str] = []
    if target_mode == ACCESS_MODE_ADMINISTRATORS:
        conflicting_role_ids = list(widening_role_ids)
        conflicting_user_ids = list(widening_user_ids)
    elif target_mode == ACCESS_MODE_ROLES:
        conflicting_role_ids = [rid for rid in widening_role_ids if rid not in selected_set]
        conflicting_user_ids = list(widening_user_ids)

    return {
        "has_conflict": bool(conflicting_role_ids or conflicting_user_ids),
        "conflicting_role_ids": conflicting_role_ids,
        "conflicting_user_ids": conflicting_user_ids,
        "widening_role_ids": widening_role_ids,
        "widening_user_ids": widening_user_ids,
        "inherited_restrictions": effective_eval["inherited_restrictions"],
        "has_inherited_restrictions": effective_eval["has_inherited_restrictions"],
        "effective_access_unconditional": effective_eval["effective_access_unconditional"],
        "effective_restriction_reasons": effective_eval["effective_restriction_reasons"],
    }


def detect_replaceable_command_overrides(
    guild_id: int | str,
    command_overrides: list[dict[str, Any]],
) -> dict[str, Any]:
    """Identify existing command-level user/channel overrides that a PUT will replace."""
    gid_str = str(guild_id)
    user_overrides = [dict(ov) for ov in command_overrides if ov["type"] == PERM_TYPE_USER]
    channel_overrides = [dict(ov) for ov in command_overrides if ov["type"] == PERM_TYPE_CHANNEL]
    role_overrides = [
        dict(ov)
        for ov in command_overrides
        if ov["type"] == PERM_TYPE_ROLE and str(ov["id"]) != gid_str
    ]
    return {
        "requires_confirmation": bool(user_overrides or channel_overrides),
        "user_overrides": user_overrides,
        "channel_overrides": channel_overrides,
        "role_overrides": role_overrides,
    }


def compute_policy_sync_status(
    *,
    guild_id: int | str,
    live_command_id: str,
    stored_policy: dict[str, Any] | None,
    discord_command_overrides: list[dict[str, Any]],
) -> str:
    """Compute sync status between SQLite ``command_access_policies`` and live Discord state."""
    if stored_policy is None:
        return "unconfigured"
    if not stored_policy.get("valid", True):
        return "invalid_stored_policy"
    if str(stored_policy["discord_command_id"]) != str(live_command_id):
        return "command_re_registered"

    try:
        expected_perms = build_discord_permissions_list(
            guild_id,
            stored_policy["access_mode"],
            stored_policy["role_ids"],
        )
    except ValueError:
        return "invalid_stored_policy"

    expected_norm = normalize_permission_tuples(expected_perms)
    actual_norm = normalize_permission_tuples(discord_command_overrides)
    if expected_norm is None or actual_norm != expected_norm:
        return "discord_drift"
    return "in_sync"


def put_and_verify_command_permissions(
    *,
    application_id: str,
    guild_id: int | str,
    command_id: str,
    user_access_token: str,
    permissions_payload: list[dict[str, Any]],
    bot_token: str | None = None,
) -> list[dict[str, Any]]:
    """Execute one single-command PUT with user Bearer token and verify returned tuples."""
    app_id = parse_snowflake_str(application_id)
    gid_str = parse_snowflake_str(guild_id)
    cid_str = parse_snowflake_str(command_id)
    if not app_id or not gid_str or not cid_str:
        raise ValueError("Invalid application_id, guild_id, or command_id for PUT.")
    if not isinstance(user_access_token, str) or not user_access_token.strip():
        raise ValueError("Missing user OAuth2 access token for PUT.")

    expected_tuples = normalize_permission_tuples(permissions_payload)
    if expected_tuples is None:
        raise ValueError("Invalid permissions_payload for Discord PUT.")

    url = f"{DISCORD_API}/applications/{app_id}/guilds/{gid_str}/commands/{cid_str}/permissions"
    try:
        resp = _req.put(
            url,
            headers={
                "Authorization": f"Bearer {user_access_token.strip()}",
                "Content-Type": "application/json",
            },
            json={"permissions": permissions_payload},
            timeout=10,
        )
    except _req.RequestException as exc:
        raise DiscordCommandApiError(
            502,
            "discord_network_error",
            f"Network error applying command permissions on Discord ({type(exc).__name__}).",
        ) from exc

    if resp.status_code == 401:
        raise DiscordCommandApiError(
            401,
            "oauth_reauth_required",
            "Discord rejected your OAuth authorization. Please re-authorize command permissions.",
            discord_code=_parse_discord_error_code(resp),
        )

    if resp.status_code == 403:
        raise DiscordCommandApiError(
            403,
            "discord_forbidden",
            "Discord denied permission to update this command's overrides.",
            discord_code=_parse_discord_error_code(resp),
        )

    if resp.status_code == 404:
        d_code = _parse_discord_error_code(resp)
        registry_refreshed = False
        if d_code == 10063:
            # Unknown Application Command: refresh cached command registry immediately.
            try:
                if bot_token or os.getenv("DISCORD_TOKEN", "").strip():
                    fetch_global_slash_commands(
                        bot_token, application_id=app_id, refresh=True
                    )
                    registry_refreshed = True
            except Exception:
                invalidate_global_slash_commands_cache(app_id, bot_token)
        raise DiscordCommandApiError(
            404,
            "command_not_found",
            "Command is no longer registered on Discord; command registry refreshed.",
            discord_code=d_code,
            extra={"registry_refreshed": registry_refreshed},
        )

    if resp.status_code == 429:
        raise DiscordCommandApiError(
            429,
            "rate_limited",
            "Discord rate-limited command permission updates. Retry after the cooldown.",
            retry_after=_parse_retry_after(resp),
        )

    if resp.status_code != 200:
        d_code = _parse_discord_error_code(resp)
        status_out = 502 if resp.status_code >= 500 else resp.status_code
        raise DiscordCommandApiError(
            status_out,
            "discord_put_failed",
            f"Discord returned HTTP {resp.status_code} updating command permissions.",
            discord_code=d_code,
        )

    # Always invalidate guild command permissions cache once Discord returned 200.
    invalidate_guild_command_permissions_cache(gid_str, bot_token)

    def _diagnostic_live_reread() -> dict[str, Any]:
        re_read_matched = False
        re_read_count: int | None = None
        if bot_token or os.getenv("DISCORD_TOKEN", "").strip():
            try:
                live_state = fetch_guild_command_permissions(
                    int(gid_str),
                    bot_token,
                    application_id=app_id,
                    refresh=True,
                )
                live_cmd_perms = live_state["command_overrides"].get(cid_str, [])
                live_norm = normalize_permission_tuples(live_cmd_perms)
                re_read_count = len(live_cmd_perms)
                re_read_matched = (live_norm == expected_tuples)
            except Exception:
                pass
        return {
            "re_read_matched": re_read_matched,
            "live_override_count": re_read_count,
        }

    try:
        body = resp.json()
    except ValueError as exc:
        raise DiscordCommandApiError(
            502,
            "discord_verification_mismatch",
            "Discord returned non-JSON response on command permissions update.",
            extra=_diagnostic_live_reread(),
        ) from exc

    if not isinstance(body, dict):
        raise DiscordCommandApiError(
            502,
            "discord_verification_mismatch",
            "Discord returned an unexpected response shape on command permissions update.",
            extra=_diagnostic_live_reread(),
        )

    ret_id = parse_snowflake_str(body.get("id"))
    ret_app_id = parse_snowflake_str(body.get("application_id"))
    ret_gid = parse_snowflake_str(body.get("guild_id"))
    returned_tuples = normalize_permission_tuples(body.get("permissions"))

    identity_mismatch = (
        ret_id != cid_str
        or ret_app_id != app_id
        or ret_gid != gid_str
    )
    if (
        identity_mismatch
        or returned_tuples is None
        or returned_tuples != expected_tuples
    ):
        raise DiscordCommandApiError(
            502,
            "discord_verification_mismatch",
            (
                "Discord response identity fields (id, application_id, or guild_id) "
                "were missing, malformed, or did not match the target command."
                if identity_mismatch
                else "Discord returned permission tuples that did not match the requested policy."
            ),
            extra=_diagnostic_live_reread(),
        )

    return [
        {"id": tid, "type": ttype, "permission": tperm}
        for (tid, ttype, tperm) in returned_tuples
    ]


def parse_stored_policy_row(
    guild_id: int | str,
    row: tuple | dict,
) -> dict[str, Any]:
    """Parse and validate a ``command_access_policies`` SQLite row safely."""
    gid_str = str(guild_id)
    if isinstance(row, dict):
        cmd_name = str(row["command_name"])
        cmd_id = str(row["discord_command_id"])
        mode = str(row["access_mode"])
        raw_roles = row["role_ids_json"]
        updated_by = row["updated_by"]
        updated_at = str(row["updated_at"])
    else:
        cmd_name, cmd_id, mode, raw_roles, updated_by, updated_at = row

    valid = True
    role_ids: list[str] = []
    if mode not in VALID_ACCESS_MODES or not parse_snowflake_str(cmd_id):
        valid = False
    else:
        try:
            parsed_roles = json.loads(raw_roles) if isinstance(raw_roles, str) else raw_roles
            if not isinstance(parsed_roles, list):
                valid = False
            else:
                seen: set[str] = set()
                for item in parsed_roles:
                    ps = parse_snowflake_str(item)
                    if not ps or ps == gid_str or ps in seen:
                        valid = False
                        break
                    seen.add(ps)
                    role_ids.append(ps)
        except (TypeError, ValueError):
            valid = False

        if valid:
            if mode in (ACCESS_MODE_EVERYONE, ACCESS_MODE_ADMINISTRATORS) and role_ids:
                valid = False
            elif mode == ACCESS_MODE_ROLES and not (1 <= len(role_ids) <= MAX_SELECTED_ROLES):
                valid = False

    return {
        "command_name": str(cmd_name),
        "discord_command_id": str(cmd_id),
        "access_mode": str(mode),
        "role_ids": role_ids if valid else [],
        "updated_by": str(updated_by),
        "updated_at": str(updated_at),
        "valid": valid,
        "runtime_rejected": _stored_policy_rejected_by_runtime(
            str(mode), raw_roles, gid_str
        ),
    }


def _stored_policy_rejected_by_runtime(
    access_mode: object, raw_role_ids: object, guild_id: object
) -> bool:
    """Whether :func:`utils.command_gating._evaluate_access_policy_gate` denies
    a stored command-access policy row.

    This is deliberately derived from the two fields the runtime gate actually
    reads — the access mode and the role payload — and not from the parser's
    generic ``valid`` flag, which also covers ``discord_command_id`` (Discord
    sync metadata the runtime never consults). Fail closed: an empty or
    unparseable role payload counts as rejected.

    This mirrors the runtime gate's own checks: a role id equal to the guild id,
    duplicates, and the per-mode emptiness/count rules (``everyone`` /
    ``administrators`` must carry no roles; ``roles`` needs 1..99) all deny.
    """
    if access_mode not in VALID_ACCESS_MODES:
        return True
    parsed_roles: Any
    try:
        parsed_roles = (
            json.loads(raw_role_ids) if isinstance(raw_role_ids, str) else raw_role_ids
        )
    except (TypeError, ValueError):
        return True
    if not isinstance(parsed_roles, list):
        return True
    gid_str = parse_snowflake_str(guild_id) if guild_id is not None else None
    seen: set[str] = set()
    for item in parsed_roles:
        # Mirror the runtime gate exactly: bool/None are rejected, ints are
        # accepted, and strings go through the same snowflake validation.
        if isinstance(item, bool) or item is None:
            return True
        ps = parse_snowflake_str(item)
        if ps is None:
            return True
        if ps == gid_str or ps in seen:
            return True
        seen.add(ps)
    # Per-mode role payload rules: a saved policy row whose roles the runtime
    # gate rejects is never reported as an unrestricted Discord default.
    if access_mode in (ACCESS_MODE_EVERYONE, ACCESS_MODE_ADMINISTRATORS):
        return bool(parsed_roles)
    if access_mode == ACCESS_MODE_ROLES:
        return not (1 <= len(parsed_roles) <= MAX_SELECTED_ROLES)
    return True


def utc_iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def require_live_command_management_authority(guild, actor):
    snapshot = fetch_live_guild_auth_snapshot(guild, actor)
    member = snapshot["member"]
    permissions = compute_member_guild_permissions(
        str(guild), str(snapshot["owner_id"]), str(actor),
        set(map(str, member.get("roles", []))), snapshot["role_map"],
        member_obj=member,
    )
    if not (str(actor) == str(snapshot["owner_id"])
            or permissions & PERM_ADMINISTRATOR
            or (permissions & PERM_MANAGE_GUILD
                and permissions & PERM_MANAGE_ROLES)):
        raise CommandAccessValidationError(
            403, "discord_insufficient_permissions",
            "Discord requires Administrator or Manage Server and Manage Roles.")
