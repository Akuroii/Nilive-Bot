"""Guild-Install-only interaction authorization (User-Install access blocker).

Background
----------
Nero can be added in two different ways:

* **Guild Install** — a server administrator adds the bot *to a server*. The
  bot becomes a member of that guild and serves its members.
* **User Install** — a single user adds the application to their *own* account.
  That user may then invoke it from any server or DM, whether or not Nero was
  ever added there.

Only the first is a supported deployment. This module makes that a hard,
central rule, so a personal installation cannot reach server features or stand
in for the bot actually being a member of the guild.

What "the installation context" actually is
-------------------------------------------
Discord sends ``authorizing_integration_owners`` on every interaction: a map of
installation-type -> the id that authorized it.

* key ``"0"`` (**GUILD_INSTALL**) -> the ``guild_id`` that authorized it.
* key ``"1"`` (**USER_INSTALL**)  -> the ``user_id`` that authorized it.

Both keys can be present on one interaction: a user who installed the app
personally and is also in a server that installed it produces *two*
authorizations in the same payload. The presence of key ``"1"`` therefore says
nothing about whether a guild authorization also exists — and discord.py's
``is_user_integration()`` is a plain ``self.user.id == owners.get(1)`` test
with no reference to ``is_guild_integration()``, so the two helpers are **not**
mutually exclusive. Treating them as exclusive silently rejects legitimate
Guild-Install traffic. The policy below reads the map directly and only cares
that a guild authorization for *this* guild exists.

Runtime facts this module relies on (verified against discord.py 2.7.1)
----------------------------------------------------------------------
1. **Autocomplete never reaches ``CommandTree.interaction_check``.** In
   ``app_commands/tree.py`` the autocomplete branch (type 4) returns before any
   check runs, so a gate installed only on the tree check would leave
   autocomplete — which performs database reads — ungated.
2. Component and modal interactions are routed to a stored view/modal from
   ``ConnectionState.parse_interaction_create`` *before* the ``on_interaction``
   event fires, and there is no public extension point on ``Interaction``
   itself. Two hooks do catch everything:

   * ``Client.dispatch`` — ``parse_interaction_create`` ends by dispatching
     ``'interaction'`` through ``self.dispatch``, which is the per-client bound
     method handed to ``ConnectionState``. Filtering there stops the public
     event (the custom-id fallback dispatchers in ``cogs/shop.py`` and
     ``cogs/reactionroles.py``) without touching the already-scheduled view
     task.
   * ``View._scheduled_task`` / ``Modal._scheduled_task`` — the coroutines that
     actually execute the component callback. They run the item's
     ``interaction_check`` and then **ignore the result and call the callback
     regardless**, so a check that merely returns ``False`` does not stop a
     button. The guard has to sit in the task itself.

3. ``Interaction`` uses ``__slots__`` and is neither weak-referenceable nor
   extensible, so the verdict is memoised by interaction id with a bounded map
   instead.

Because every one of those hooks funnels into :func:`enforce_interaction` — and
``enforce_interaction`` is itself idempotent per interaction — an interaction
rejected on one path cannot slip through another, and one rejection produces
exactly one audit line and one ephemeral reply.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Optional, Tuple

# Installation-type keys of `authorizing_integration_owners`.
GUILD_INSTALL = 0
USER_INSTALL = 1

# Machine-stable rejection reasons (logged; asserted by the tests).
REASON_NO_GUILD = "missing_guild_context"
REASON_CONTEXT_MISSING = "authorizing_context_missing"
REASON_CONTEXT_MALFORMED = "authorizing_context_malformed"
REASON_USER_INSTALL_ONLY = "user_install_only"
REASON_FOREIGN_GUILD = "authorization_for_another_guild"
REASON_NO_CLIENT = "client_unavailable"
REASON_NOT_MEMBER = "bot_not_guild_member"
REASON_MEMBERSHIP_UNVERIFIABLE = "membership_unverifiable"

DENIAL_GUILD = (
    "Nero isn't installed on this server. A server administrator needs to add "
    "Nero to this server before it can be used here."
)
DENIAL_DM = "Nero can't be used in direct messages. Add Nero to a server first."

# Interaction types that may legally receive a message response.
# Autocomplete (type 4) must never be answered with a message.
_RESPONDABLE_TYPES = frozenset({2, 3, 5})

# Upper bound on memoised verdicts, so a long-lived process cannot grow.
_VERDICT_CACHE_LIMIT = 4096


# ─── payload readers ────────────────────────────────────────────────────────

def _raw_type(interaction: Any) -> Optional[int]:
    """Interaction type as a plain int, or None when unreadable."""
    itype = getattr(interaction, "type", None)
    value = getattr(itype, "value", itype)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _integration_owners(interaction: Any) -> Optional[dict]:
    """``authorizing_integration_owners`` as ``{int: int}``.

    Returns ``None`` when the field is entirely absent (legacy/unknown
    payload), and ``{}`` when it is present but unusable, so callers can tell
    "missing" apart from "malformed".
    """
    raw = getattr(interaction, "_integration_owners", None)
    if raw is None:
        data = getattr(interaction, "data", None)
        if isinstance(data, dict):
            raw = data.get("authorizing_integration_owners")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return {}
    owners: dict = {}
    for key, value in raw.items():
        # Keys arrive as strings over the wire; tolerate ints in test doubles.
        try:
            owner_key = int(key)
            owner_value = int(value)
        except (TypeError, ValueError):
            return {}  # one unreadable entry makes the whole map untrustworthy
        if owner_key not in (GUILD_INSTALL, USER_INSTALL) or owner_value <= 0:
            return {}
        owners[owner_key] = owner_value
    return owners


def owner_of(owners: Optional[dict], kind: int) -> Optional[int]:
    """The id that authorized installation `kind`, or None."""
    if not isinstance(owners, dict):
        return None
    return owners.get(kind)


def installation_context(interaction: Any) -> str:
    """Audit label for a rejection line.

    ``guild_install``          a guild authorization for this guild exists
    ``user_install_only``      user authorization present, no qualifying guild one
    ``foreign_guild``          a guild authorization exists, but for another guild
    ``none``                   the map is present but carries no recognized entry
    ``unknown``                the map is missing or unreadable

    Never raises: this runs on the rejection path, which must not fail.
    """
    owners = _integration_owners(interaction)
    if owners is None:
        return "unknown"
    if not owners:
        return "none"
    guild_id = getattr(interaction, "guild_id", None)
    guild_owner = owner_of(owners, GUILD_INSTALL)
    if isinstance(guild_id, int) and not isinstance(guild_id, bool) and guild_owner == guild_id:
        return "guild_install"
    if guild_owner is not None:
        return "foreign_guild"
    if owner_of(owners, USER_INSTALL) is not None:
        return "user_install_only"
    return "none"


# ─── authorization ──────────────────────────────────────────────────────────

def evaluate_interaction_context(interaction: Any) -> Tuple[bool, str]:
    """Decide whether this interaction is a valid Guild-Install invocation.

    Pure: no I/O, no database, no network, no Discord request. Returns
    ``(allowed, reason)`` with ``reason == "ok"`` when allowed. Anything
    unreadable or ambiguous fails closed.
    """
    # 1. There must be a real guild the invocation is happening in.
    guild_id = getattr(interaction, "guild_id", None)
    if isinstance(guild_id, bool) or not isinstance(guild_id, int) or guild_id <= 0:
        return False, REASON_NO_GUILD

    # 2. The authorization map must be present and usable.
    owners = _integration_owners(interaction)
    if owners is None:
        return False, REASON_CONTEXT_MISSING
    if not owners:
        return False, REASON_CONTEXT_MALFORMED

    # 3. A Guild Install authorization for *this* guild must exist. A
    #    User-Install authorization alone never qualifies, even when the
    #    payload carries a guild_id: the user-installed app can be invoked in
    #    any server, including ones Nero was never added to.
    guild_owner = owner_of(owners, GUILD_INSTALL)
    if guild_owner is None:
        if owner_of(owners, USER_INSTALL) is not None:
            return False, REASON_USER_INSTALL_ONLY
        return False, REASON_CONTEXT_MALFORMED
    if guild_owner != guild_id:
        return False, REASON_FOREIGN_GUILD

    # 4. Nero must actually be a member of that guild. The client guild cache
    #    contains only guilds the bot is in, so a hit is proof of membership
    #    and needs no API request.
    client = getattr(interaction, "client", None)
    if client is None or not callable(getattr(client, "get_guild", None)):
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
        has_roles = bool(getattr(guild, "roles", None))
    except Exception:
        has_roles = False
    if not has_roles:
        # A stub built from a partial payload is not proof of membership.
        return False, REASON_MEMBERSHIP_UNVERIFIABLE

    return True, "ok"


def log_rejection(interaction: Any, reason: str) -> None:
    """One audit line per rejection. Details stay in the server log."""
    user = getattr(interaction, "user", None)
    data = getattr(interaction, "data", None)
    command = getattr(interaction, "command", None)
    label = getattr(command, "qualified_name", None) if command is not None else None
    if not label and isinstance(data, dict):
        label = data.get("name") or data.get("custom_id")
    if not label:
        label = "type:%s" % _raw_type(interaction)
    print(
        "[SECURITY] rejected interaction"
        f" user={getattr(user, 'id', '?')}"
        f" guild={getattr(interaction, 'guild_id', None)}"
        f" target={str(label)[:120]}"
        f" context={installation_context(interaction)}"
        f" reason={reason}"
        f" ts={datetime.now(timezone.utc).isoformat(timespec='seconds')}",
        flush=True,
    )


async def _send_denial(interaction: Any) -> None:
    """Best-effort ephemeral denial. A failure here never allows execution."""
    if _raw_type(interaction) not in _RESPONDABLE_TYPES:
        return  # autocomplete (4) and unknown types get no message
    response = getattr(interaction, "response", None)
    if response is None:
        return
    try:
        is_done = getattr(response, "is_done", None)
        if callable(is_done) and is_done():
            return
        guild_id = getattr(interaction, "guild_id", None)
        has_guild = isinstance(guild_id, int) and not isinstance(guild_id, bool) and guild_id > 0
        await response.send_message(DENIAL_GUILD if has_guild else DENIAL_DM, ephemeral=True)
    except Exception:
        pass


# Verdict memo, so one interaction travelling through several hooks is
# evaluated once and produces one audit line / one reply.
_verdicts: dict = {}


def _interaction_key(interaction: Any) -> Optional[int]:
    iid = getattr(interaction, "id", None)
    return iid if isinstance(iid, int) and not isinstance(iid, bool) else None


def reset_verdict_cache() -> None:
    """Clear the per-interaction verdict memo.

    Production never needs this — Discord interaction ids are globally unique,
    which is what makes the memo safe — but tests reuse ids and need a clean
    slate between cases.
    """
    _verdicts.clear()


async def enforce_interaction(interaction: Any) -> bool:
    """Single choke point for every interaction entry point.

    Returns True only for a fully authorized Guild-Install invocation. On
    rejection it logs one audit line, answers once with an ephemeral
    explanation, and returns False. Any internal error still returns False.
    """
    key = _interaction_key(interaction)
    if key is not None and key in _verdicts:
        return _verdicts[key] is True

    try:
        allowed, reason = evaluate_interaction_context(interaction)
    except Exception as exc:  # fail closed
        allowed, reason = False, "gate_error:%s" % type(exc).__name__

    if not allowed:
        try:
            log_rejection(interaction, reason)
        except Exception:
            pass
        await _send_denial(interaction)

    if key is not None:
        if len(_verdicts) >= _VERDICT_CACHE_LIMIT:
            _verdicts.clear()
        _verdicts[key] = allowed
    return allowed


# ─── guard installation ─────────────────────────────────────────────────────

_GATE_MARKER = "__guild_install_gate__"


def _is_gated(func) -> bool:
    return getattr(func, _GATE_MARKER, False) is True


def _mark_gated(func):
    try:
        setattr(func, _GATE_MARKER, True)
    except Exception:  # pragma: no cover - builtins don't allow attributes
        pass
    return func


def install_interaction_guards() -> bool:
    """Install the centralized gate on every interaction dispatch path.

    Idempotent **per hook**: each wrapper is marked, so calling this again
    never stacks a second gate on the same function, while a hook that some
    other code has replaced since (a reload, a test, a future library) is
    wrapped again rather than silently left open. Returns True when every hook
    is gated.

    See the module docstring for why each of the three hooks is required.
    """
    import discord
    import discord.ext.commands  # explicit: `discord.ext` is not an attribute of the package

    # (1) Application commands, context-menu commands *and* autocomplete.
    #     `CommandTree._call` is the one coroutine every one of them goes
    #     through (`_from_interaction` -> wrapper -> `_call`, which dispatches
    #     autocomplete after the tree's own `interaction_check` has already
    #     been skipped). Gating here covers the case the tree check cannot.
    current_call = discord.app_commands.CommandTree._call
    if not _is_gated(current_call):
        original_call = current_call

        async def _call(self, interaction, /):
            if not await enforce_interaction(interaction):
                interaction.command_failed = True
                return
            return await original_call(self, interaction)

        discord.app_commands.CommandTree._call = _mark_gated(_call)

    # (2) Component callbacks and modal submissions, where they actually run.
    current_view_task = discord.ui.View._scheduled_task
    if not _is_gated(current_view_task):
        original_view_task = current_view_task

        async def view_task(self, item, interaction, /):
            if not await enforce_interaction(interaction):
                return
            return await original_view_task(self, item, interaction)

        discord.ui.View._scheduled_task = _mark_gated(view_task)

    current_modal_task = discord.ui.Modal._scheduled_task
    if not _is_gated(current_modal_task):
        original_modal_task = current_modal_task

        async def modal_task(self, interaction, components, namespace, /):
            if not await enforce_interaction(interaction):
                return
            return await original_modal_task(self, interaction, components, namespace)

        discord.ui.Modal._scheduled_task = _mark_gated(modal_task)

    # (3) The public `on_interaction` event (custom-id fallback listeners).
    #     The ConnectionState gets this exact bound method at construction
    #     time, so wrapping the class method here is what makes the filter
    #     effective for a live client (see `guard_client` for an already-built
    #     connection).
    current_dispatch = discord.Client.dispatch
    original_dispatch = current_dispatch

    def dispatch(self, event, /, *args, **kwargs):
        if event == "interaction" and args:
            interaction = args[0]
            # Synchronous hook: evaluate only the pure part here. A rejection
            # still reaches any awaiting hook (which sends the denial), so the
            # event alone is suppressed rather than answered twice.
            try:
                allowed, reason = evaluate_interaction_context(interaction)
            except Exception as exc:
                allowed, reason = False, "gate_error:%s" % type(exc).__name__
            if not allowed:
                key = _interaction_key(interaction)
                if key is not None:
                    _verdicts[key] = False
                print(
                    "[SECURITY] suppressed on_interaction"
                    f" user={getattr(getattr(interaction, 'user', None), 'id', '?')}"
                    f" guild={getattr(interaction, 'guild_id', None)}"
                    f" reason={reason}",
                    flush=True,
                )
                return
        return original_dispatch(self, event, *args, **kwargs)

    if not _is_gated(current_dispatch):
        discord.Client.dispatch = _mark_gated(dispatch)
    return True


__all__ = (
    "GUILD_INSTALL",
    "USER_INSTALL",
    "DENIAL_GUILD",
    "DENIAL_DM",
    "REASON_NO_GUILD",
    "REASON_CONTEXT_MISSING",
    "REASON_CONTEXT_MALFORMED",
    "REASON_USER_INSTALL_ONLY",
    "REASON_FOREIGN_GUILD",
    "REASON_NO_CLIENT",
    "REASON_NOT_MEMBER",
    "REASON_MEMBERSHIP_UNVERIFIABLE",
    "evaluate_interaction_context",
    "enforce_interaction",
    "install_interaction_guards",
    "installation_context",
    "log_rejection",
    "owner_of",
    "reset_verdict_cache",
)
