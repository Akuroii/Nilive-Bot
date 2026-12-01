"""P0 central interaction authorization gate (User-Install execution blocker).

Incident: unauthorized users installed Nilive-Bot as a personal Discord
application (User Install) and could execute its commands in guilds where the
bot is not a member.  ``NeroCommandTree.interaction_check`` used to allow any
guild-less interaction early and never verified the *installation context* or
actual bot membership, so a user-installed invocation reached command
callbacks (and their database reads/writes) with nothing but an ``interaction``
payload to its name.

Every runtime interaction path now funnels through this module *before* any
command-specific check, database read, or callback:

  * application commands + autocomplete  -> ``NeroCommandTree.interaction_check``
    (main.py) calls :func:`enforce_interaction` first;
  * buttons / selects / modals / dynamic items -> ``install_ui_gates()``
    wraps the documented ``discord.ui`` ``interaction_check`` hooks
    (``View``, ``Modal``, ``Item``) so every component callback is gated;
  * the two custom-id fallback listeners (``cogs/shop.py``,
    ``cogs/reactionroles.py``) call :func:`enforce_interaction` directly.

Policy (fail-closed — anything unverifiable is rejected):

  1. the interaction must be a user-install? -> reject (``is_user_integration()``);
  2. a real ``guild_id`` must exist            -> reject DM / private channels;
  3. ``is_guild_integration()`` must be True   -> rejects legacy/ambiguous
     payloads that carry no ``authorizing_integration_owners`` as well as
     context mismatches (verified against discord.py 2.7.1, which returns
     exact ``bool``\ s for both helpers — see ``tests/test_interaction_security.py``);
  4. ``interaction.client.get_guild(guild_id)`` must return the actual bot
     guild — a cache stub created from a partial interaction payload has no
     roles and/or is marked unavailable, so it does not count as membership;
  5. the guild must pass the configured allowlist policy
     (``utils/guild_allowlist.decide`` — reject only in ``enforce`` mode);
  6. the guild must not be on the persistent blocklist
     (``utils/guild_blocklist`` — one SQLite read, part of authorization,
     fail-open on read errors exactly like the blocklist module's own
     documented fail-safe rules; the join/sweep lifecycle still applies).

Steps 1-5 are pure (no I/O, no database).  A rejected interaction therefore
never touches the database at all — that is regression-tested.

Test-support helper: :func:`as_authorized_guild_interaction` configures a
*stand-in object* (never real gateway traffic) so existing unit tests can keep
driving the production gates with their own fakes.  It does not — and cannot —
disable enforcement for a real ``discord.Interaction``: production traffic is
always constructed by discord.py from gateway payloads and therefore always
satisfies steps 1-4 with real values.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Optional, Tuple

from utils import guild_allowlist

# Generic, detail-free reply.  Rejection specifics belong in the server log
# only — never in a public/ephemeral response.
DENIAL_MESSAGE = "This interaction can't be used here."

# Machine-stable rejection reasons (logged, asserted by tests).
REASON_USER_INSTALL = "user_install"
REASON_NO_GUILD = "missing_guild_context"
REASON_CONTEXT_UNVERIFIED = "integration_context_unverified"
REASON_NO_CLIENT = "client_unavailable"
REASON_NOT_MEMBER = "bot_not_guild_member"
REASON_MEMBERSHIP_UNVERIFIABLE = "membership_unverifiable"
REASON_NOT_ALLOWLISTED = "guild_not_allowlisted"
REASON_BLOCKLISTED = "guild_blocklisted"

# Interaction types that may legally receive an interaction response.
# (Autocomplete — type 4 — must never be answered with a message.)
_RESPONDABLE_TYPES = frozenset({2, 3, 5})  # application_command, component, modal_submit


def _raw_type(interaction: Any) -> Optional[int]:
    """Interaction type as a plain int (enum, int, or unknown -> None)."""
    itype = getattr(interaction, "type", None)
    value = getattr(itype, "value", itype)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _installation_context(interaction: Any) -> str:
    """'user_install' | 'guild_install' | 'unknown' for the audit log."""
    try:
        if interaction.is_user_integration() is True:
            return "user_install"
        if interaction.is_guild_integration() is True:
            return "guild_install"
    except Exception:
        return "unknown"
    return "unknown"


def _command_label(interaction: Any) -> str:
    """Best-effort command/component name for the audit log (never raises)."""
    try:
        command = getattr(interaction, "command", None)
        name = getattr(command, "qualified_name", None)
        if name:
            return str(name)
    except Exception:
        pass
    data = getattr(interaction, "data", None)
    if isinstance(data, dict):
        if data.get("name"):
            return str(data["name"])
        if data.get("custom_id"):
            return "component:%s" % str(data["custom_id"])[:120]
    raw = _raw_type(interaction)
    return "interaction_type:%s" % (raw if raw is not None else "?")


def log_rejection(interaction: Any, reason: str) -> None:
    """Security audit line: user, guild, command, context, timestamp.

    Details go to the server log only — callers must keep the user-facing
    response generic (:data:`DENIAL_MESSAGE`).
    """
    user = getattr(interaction, "user", None)
    user_id = getattr(user, "id", "?")
    guild_id = getattr(interaction, "guild_id", None)
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(
        "[SECURITY] REJECTED interaction"
        f" user={user_id}"
        f" guild={guild_id if guild_id is not None else 'none'}"
        f" command={_command_label(interaction)}"
        f" context={_installation_context(interaction)}"
        f" reason={reason}"
        f" ts={ts}",
        flush=True,
    )


async def _send_denial(interaction: Any) -> None:
    """Best-effort generic denial; a response failure never allows execution."""
    # Autocomplete (type 4) must never receive a message response.  Every
    # other interaction type — including doubles that do not carry a type —
    # gets the generic denial when a response slot is available.
    if _raw_type(interaction) == 4:
        return
    response = getattr(interaction, "response", None)
    if response is None:
        return
    try:
        done = getattr(response, "is_done", None)
        if done is not None and done():
            return
        await response.send_message(DENIAL_MESSAGE, ephemeral=True)
    except Exception:
        pass


def evaluate_interaction_context(interaction: Any) -> Tuple[bool, str]:
    """Steps 1-5 of the policy.  Pure: no I/O, no database, no network.

    Returns ``(allowed, reason)``.  ``reason`` is ``\"ok"`` when allowed.
    Everything unreadable/unverifiable fails closed.
    """
    # 1. User-Install execution is never allowed, even for users who
    #    authorized the app before User Install was disabled in the portal.
    try:
        if interaction.is_user_integration() is True:
            return False, REASON_USER_INSTALL
    except Exception:
        return False, REASON_CONTEXT_UNVERIFIED

    # 2. A real guild interaction is required (rejects DMs and private channels).
    guild_id = getattr(interaction, "guild_id", None)
    if not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0:
        return False, REASON_NO_GUILD

    # 3. The authorizing integration must be exactly this guild (Guild Install).
    #    discord.py 2.7.1: is_guild_integration() is True iff
    #    guild_id == authorizing_integration_owners[0]; legacy payloads without
    #    the field yield False here -> rejected as ambiguous/unverifiable.
    try:
        if interaction.is_guild_integration() is not True:
            return False, REASON_CONTEXT_UNVERIFIED
    except Exception:
        return False, REASON_CONTEXT_UNVERIFIED

    # 4. Actual membership: the guild must be a full guild the bot is in.
    #    ``client.get_guild`` can return a stub created from the partial
    #    ``guild`` object of an interaction payload (no roles, or unavailable);
    #    such stubs are not proof of membership.
    client = getattr(interaction, "client", None)
    if client is None:
        return False, REASON_NO_CLIENT
    try:
        guild = client.get_guild(guild_id)
    except Exception:
        return False, REASON_NO_CLIENT
    if guild is None:
        return False, REASON_NOT_MEMBER
    if getattr(guild, "unavailable", False):
        return False, REASON_MEMBERSHIP_UNVERIFIABLE
    try:
        roles = getattr(guild, "roles", None)
        has_roles = bool(roles)
    except Exception:
        has_roles = False
    if not has_roles:
        # Partial/stub guild object — membership cannot be verified.
        return False, REASON_MEMBERSHIP_UNVERIFIABLE

    # 5. Configured allowlist policy (env-based, cached, no I/O).
    try:
        verdict = guild_allowlist.decide(guild_allowlist.get_config(), guild_id)
    except Exception as exc:
        # Fail closed: if the configured policy cannot be evaluated we do not
        # know that the guild is approved, so we do not run anything.
        print(f"[SECURITY] allowlist evaluation failed for guild {guild_id}: {exc!r}", flush=True)
        return False, REASON_CONTEXT_UNVERIFIED
    if verdict == guild_allowlist.LEAVE:
        return False, REASON_NOT_ALLOWLISTED

    return True, "ok"


async def authorize_interaction(interaction: Any) -> Tuple[bool, str]:
    """Full authorization: pure context policy, then the blocklist (step 6).

    The blocklist read is part of authorization, so it runs only after steps
    1-5 passed — a rejected interaction never reaches it (zero database I/O).
    Read errors fail open, mirroring ``utils.guild_blocklist``'s documented
    fail-safe rules (the join/startup-sweep lifecycle still enforces blocks).
    """
    allowed, reason = evaluate_interaction_context(interaction)
    if not allowed:
        return False, reason

    guild_id = getattr(interaction, "guild_id", None)
    try:
        from utils import guild_blocklist
        if await guild_blocklist.is_guild_blocked(int(guild_id)):
            return False, REASON_BLOCKLISTED
    except Exception as exc:
        print(
            f"[SECURITY] blocklist check failed for guild {guild_id}: {exc!r}"
            " (failing open; lifecycle sweep still applies)",
            flush=True,
        )
    return True, "ok"


async def enforce_interaction(interaction: Any) -> bool:
    """Single choke point used by every interaction path.

    Returns ``True`` only when the interaction is fully authorized; on
    rejection it logs the audit line, sends the generic denial, and returns
    ``False``.  Any exception inside the denial path still returns ``False``
    — a logging/response failure must never let an interaction through.
    """
    try:
        allowed, reason = await authorize_interaction(interaction)
    except Exception as exc:  # fail closed: gate errors reject, never allow
        reason = f"gate_error:{type(exc).__name__}"
        allowed = False
    if allowed:
        return True
    try:
        log_rejection(interaction, reason)
    except Exception:
        pass
    await _send_denial(interaction)
    return False


# ─── UI (component / modal) gate installation ───────────────────────────────

_ui_gates_installed = False


def install_ui_gates() -> None:
    """Wrap the documented ``discord.ui`` ``interaction_check`` hooks.

    ``discord.ui.View._scheduled_task`` runs ``item._run_checks`` (which
    calls ``Item.interaction_check``, then the parent's) followed by
    ``View.interaction_check``; ``Modal._scheduled_task`` calls
    ``Modal.interaction_check``; dynamic items dispatch through
    ``Item.interaction_check`` as well.  Wrapping the three base methods
    therefore covers every button, select, modal, dynamic item, persistent
    view and plain ``discord.ui.View()`` instance — including views created
    dynamically at runtime — without touching dozens of classes.

    The six view classes that override ``interaction_check`` call
    :func:`enforce_interaction` explicitly (their overrides bypass the base
    method).  Idempotent: safe to call from every entrypoint.
    """
    global _ui_gates_installed
    if _ui_gates_installed:
        return
    import discord

    def _wrap(cls) -> None:
        original = cls.interaction_check

        async def gated(self, interaction, /):
            if not await enforce_interaction(interaction):
                return False
            return await original(self, interaction)

        cls.interaction_check = gated

    _wrap(discord.ui.View)
    _wrap(discord.ui.Modal)
    _wrap(discord.ui.Item)
    _ui_gates_installed = True


# ─── Test support ───────────────────────────────────────────────────────────

def as_authorized_guild_interaction(interaction: Any, guild_id: int) -> Any:
    """TEST SUPPORT ONLY — configure a stand-in to satisfy the gate contract.

    Unit tests drive the production gates with ``SimpleNamespace``/``MagicMock``
    doubles that carry none of the gateway's installation-context fields.  This
    helper gives a double the same security contract a real Guild-Install
    interaction has (guild id, ``is_user_integration() is False``,
    ``is_guild_integration() is True``, a client whose ``get_guild`` returns a
    full guild).  Real ``discord.Interaction`` objects never need it and are
    never passed through it in production.
    """
    guild_id = int(guild_id)
    guild = SimpleNamespace(
        id=guild_id,
        unavailable=False,
        roles=[SimpleNamespace(id=guild_id)],
        owner_id=0,
    )
    client = SimpleNamespace(
        get_guild=lambda gid, _g=guild, _want=guild_id: _g if int(gid) == _want else None
    )
    interaction.guild_id = guild_id
    interaction.client = client
    interaction.is_user_integration = lambda: False
    interaction.is_guild_integration = lambda: True
    return interaction


__all__ = (
    "DENIAL_MESSAGE",
    "REASON_USER_INSTALL",
    "REASON_NO_GUILD",
    "REASON_CONTEXT_UNVERIFIED",
    "REASON_NO_CLIENT",
    "REASON_NOT_MEMBER",
    "REASON_MEMBERSHIP_UNVERIFIABLE",
    "REASON_NOT_ALLOWLISTED",
    "REASON_BLOCKLISTED",
    "authorize_interaction",
    "enforce_interaction",
    "evaluate_interaction_context",
    "install_ui_gates",
    "log_rejection",
    "as_authorized_guild_interaction",
)
