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
1. **Autocomplete is *not* exempt from ``interaction_check``, but it is not
   safe to rely on it alone.** In ``app_commands/tree.py``, ``_call`` awaits
   ``self.interaction_check(...)`` and only then branches on
   ``interaction.type is InteractionType.autocomplete``, so autocomplete does
   pass through the check. The reason the gate is installed on
   ``CommandTree._call`` rather than on that method is different and simpler:
   ``interaction_check`` is *this bot's own override* (see ``main.py``), a
   per-tree method that subclasses, tests and future code can replace wholesale
   — and a replaced check silently removes the gate. ``_call`` is the single
   coroutine every application command, context menu and autocomplete goes
   through (``_from_interaction`` -> ``wrapper`` -> ``_call``), so wrapping it
   is what makes the gate structural rather than dependent on a method that is
   meant to be overridden.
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
     actually execute the component callback. Both **do** honour the check
     result in 2.7.1 (``allow = await item._run_checks(...) and await
     self.interaction_check(...)``, then ``if not allow: return``; the modal
     does the same with its own check). The gate lives here for a different
     reason: ``interaction_check`` is a *view*/\ *modal* method owned by each
     panel, so it is per-instance code that any cog can override — and
     overriding it, or a view that simply never defines one, would drop the
     gate. The task itself is the one coroutine every component callback must
     pass through, so the guard cannot be overridden out of existence by a
     view author.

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
    """Best-effort ephemeral denial. A failure here never allows execution.

    Two rules this function has to honour, both of which cost a real user
    feedback when they are broken:

    * **At most one reply.** Discord acknowledges an interaction exactly once,
      so a second `send_message` fails with "already acknowledged" and the user
      sees the generic "This interaction failed" instead of the explanation.
      `is_done()` is the authoritative check, and it is re-read immediately
      before sending rather than trusted from earlier in the call chain; any
      accidental duplicate is caught and swallowed.

    * **No reply where Discord forbids one.** Autocomplete (type 4) has no
      message response at all — attempting one is an API error, not a denial —
      so it is filtered out by type here rather than relying on callers.
    """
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
        # Covers a lost race (someone answered between is_done() and send) and
        # any transport failure. Never re-raised: a denial must not be able to
        # turn into a crash on the rejection path.
        pass


# Verdict memo, so one interaction travelling through several hooks is
# evaluated once and produces one audit line / one reply.
_verdicts: dict = {}

# Interactions whose denial has already been attempted, so the reply is sent
# exactly once no matter how many hooks see the interaction. This is tracked
# separately from `_verdicts` on purpose: the verdict memo is a *cache*, and a
# cached rejection must never be able to skip the denial. Before this existed,
# the dispatch hook cached `False` first and every later hook returned early
# without ever telling the user why — a blocked button click just showed the
# generic "This interaction failed".
_denied: "set[int]" = set()


def _record_verdict(key: Optional[int], allowed: bool, *, denied: bool) -> None:
    """Memoise one verdict, keeping BOTH caches bounded.

    Every write goes through here so the limit cannot be bypassed by a path
    that forgets it. The synchronous dispatch hook writes to the memo too (it
    has no alternative — it cannot await), and before this existed it was the
    one writer that ignored `_VERDICT_CACHE_LIMIT`: a flood of rejected
    interactions that never reached an awaiting hook — autocomplete, and any
    component whose view had gone away — grew the dict without bound.

    Eviction clears both caches together. That is safe in the only direction
    that matters:

    * a dropped `_verdicts` entry means the next hook re-evaluates, which is
      the conservative answer (the policy is pure and idempotent);
    * a dropped `_denied` entry could allow a second reply, but only for an
      interaction that was evicted, i.e. one of several thousand older than
      the limit — by then its 3-second acknowledgement window is long gone and
      `is_done()`/the swallowed send failure still prevents a duplicate from
      surfacing.
    """
    if key is None:
        return
    if len(_verdicts) >= _VERDICT_CACHE_LIMIT:
        _verdicts.clear()
        _denied.clear()
    _verdicts[key] = allowed
    if not allowed and denied:
        _denied.add(key)


def _interaction_key(interaction: Any) -> Optional[int]:
    iid = getattr(interaction, "id", None)
    return iid if isinstance(iid, int) and not isinstance(iid, bool) else None


def reset_verdict_cache() -> None:
    """Clear the per-interaction verdict memo and the denied-id set.

    Production never needs this — Discord interaction ids are globally unique,
    which is what makes the memo safe — but tests reuse ids and need a clean
    slate between cases.
    """
    _verdicts.clear()
    _denied.clear()


def denied_already(interaction: Any) -> bool:
    """True when this interaction has already been answered with a denial."""
    key = _interaction_key(interaction)
    return key is not None and key in _denied


async def enforce_interaction(interaction: Any) -> bool:
    """Single choke point for every interaction entry point.

    Returns True only for a fully authorized Guild-Install invocation. On
    rejection it logs one audit line, answers once with an ephemeral
    explanation, and returns False. Any internal error still returns False.
    """
    key = _interaction_key(interaction)

    if key is not None and key in _verdicts:
        allowed = _verdicts[key] is True
        if allowed:
            return True
        # A cached *rejection* must still guarantee the reply. The verdict and
        # the denial were previously the same event, so a hook that cached the
        # rejection (Client.dispatch, which runs first and cannot await) left
        # every later hook returning False before it could answer. The user was
        # told nothing. Denial delivery is now tracked independently, so it
        # happens exactly once regardless of which hook gets here first.
        if key not in _denied:
            _denied.add(key)
            await _send_denial(interaction)
        return False

    try:
        allowed, reason = evaluate_interaction_context(interaction)
    except Exception as exc:  # fail closed
        allowed, reason = False, "gate_error:%s" % type(exc).__name__

    if not allowed:
        try:
            log_rejection(interaction, reason)
        except Exception:
            pass
        if key is not None:
            _denied.add(key)
        await _send_denial(interaction)

    _record_verdict(key, allowed, denied=not allowed)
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


def _dispatch_classes() -> tuple:
    """Every class that *owns* a `dispatch` in the client hierarchy.

    Discovered from the MRO rather than hardcoded, because the owning class is
    not the obvious one: for `commands.Bot` the MRO is
    ``Bot -> BotBase -> GroupMixin -> Generic -> Client``, `Bot` does **not**
    define `dispatch`, and `BotBase` does. `ConnectionState.__init__` captured
    `BotBase.dispatch`, so patching only `Client` — or only `Bot` — leaves the
    production connection untouched.

    Base classes come first so that wrapping a subclass never has to guess
    whether its `super()` was already patched; each wrapper closes over the
    exact function it replaced.
    """
    import discord
    import discord.ext.commands

    roots = [discord.Client]
    for name in ("Bot", "AutoShardedBot"):
        cls = getattr(discord.ext.commands, name, None)
        if cls is not None:
            roots.append(cls)

    owners: list = []
    for root in roots:
        for cls in getattr(root, "__mro__", ()):
            if "dispatch" in cls.__dict__ and cls not in owners:
                owners.append(cls)
    # Base-first: a later (more derived) wrapper's super() lands on an already
    # gated method, which the memo makes cheap and the `_denied` set keeps from
    # replying twice.
    owners.reverse()
    return tuple(owners)


def _gate_dispatch_event(event: str, args: tuple) -> bool:
    """Sync pre-check for the `interaction` event.

    Returns True when the event may proceed. On rejection the verdict is
    memoised and the audit line printed; the caller drops the event. The
    denial *reply* cannot happen on this stack (it needs a coroutine and this
    hook runs inside the library's synchronous dispatch), which is exactly why
    `enforce_interaction` owns denial delivery and `_denied` guarantees it
    happens once no matter which hook gets there first.
    """
    if event != "interaction" or not args:
        return True
    interaction = args[0]
    try:
        allowed, reason = evaluate_interaction_context(interaction)
    except Exception as exc:
        allowed, reason = False, "gate_error:%s" % type(exc).__name__
    if allowed:
        return True
    # A dispatch-only rejection is recorded only so a later hook that *does*
    # run does not re-decide. It is NOT marked denied: the reply is still owed
    # to the awaiting hook. Bounded exactly like every other write.
    _record_verdict(_interaction_key(interaction), False, denied=False)
    print(
        "[SECURITY] suppressed on_interaction"
        f" user={getattr(getattr(interaction, 'user', None), 'id', '?')}"
        f" guild={getattr(interaction, 'guild_id', None)}"
        f" reason={reason}",
        flush=True,
    )
    return False


def _make_dispatch_wrapper(original_dispatch):
    """One gate wrapper around a class-level `original_dispatch`.

    Built once per class so each wrapper closes over the exact function it
    replaced; a single shared wrapper would make `Client.dispatch` and
    `BotBase.dispatch` shadow one another.
    """

    def dispatch(self, event, /, *args, **kwargs):
        if not _gate_dispatch_event(event, args):
            return
        return original_dispatch(self, event, *args, **kwargs)

    return dispatch


def _make_connection_wrapper(original_dispatch):
    """Gate wrapper for a *bound* `ConnectionState.dispatch`.

    No `self` parameter: it replaces an instance attribute that the library
    calls as `state.dispatch(event, ...)`, so a method-style signature would
    shift every argument by one.
    """

    def dispatch(event, /, *args, **kwargs):
        if not _gate_dispatch_event(event, args):
            return
        return original_dispatch(event, *args, **kwargs)

    return dispatch


def _is_bound_dispatch_gated(method) -> bool:
    """True when a *bound* `dispatch` already routes into the gate.

    Only two things count as evidence:

    * the method's own `__func__` is a gated wrapper, or
    * it was rebound by :func:`guard_client` (an instance attribute, so it is
      a plain function carrying `is_gate_wrapper`).

    A captured function that merely *matches* `__wrapped_original__` is **not**
    evidence, and treating it as such was a real bypass. `ConnectionState`
    captures a bound method at construction time; after the classes are patched
    that bound method still points at the original `BotBase.dispatch`, and the
    original is exactly what our new wrapper stores as `__wrapped_original__`.
    Matching on it therefore reports "already gated" for a connection that is
    still running the ungated original — so `guard_client` returned early and
    never rebound anything.
    """
    func = getattr(method, "__func__", None)
    if _is_gated(func):
        return True
    return (getattr(method, "is_gate_wrapper", False) is True
            or getattr(func, "is_gate_wrapper", False) is True)


def guard_client(client) -> bool:
    """Gate a client that was constructed BEFORE the hooks were installed.

    The class-level patch cannot reach it: `ConnectionState.__init__` captured
    a bound method at construction time and `application/client.py` calls
    `state.dispatch` directly. Rebinding that one instance attribute is the
    only way to cover such a client, and it is done on the instance only — no
    class, no schema, no lifecycle state is touched.

    Idempotent: a connection whose dispatch already routes into the gate is
    left alone, so repeated calls never stack wrappers.
    """
    if client is None:
        return False
    state = getattr(client, "_connection", None)
    if state is None:
        return False
    current = getattr(state, "dispatch", None)
    if not callable(current):
        return False
    if getattr(current, "is_gate_wrapper", False) is True:
        return True  # already rebinds into the gate
    try:
        if _is_bound_dispatch_gated(current):
            return True
    except Exception:
        pass
    gate = _make_connection_wrapper(current)
    gate.is_gate_wrapper = True
    try:
        state.dispatch = gate
    except Exception:
        return False
    return True


def boot_guards(client=None) -> bool:
    """Entry point used by `main.py` at startup.

    Kept as one call so the two halves cannot drift apart in the boot path:
    class-level hooks (which must run before any client is constructed) plus a
    rebind of an already-built connection, if one is passed. Both halves are
    idempotent, so calling this more than once — or calling it before and
    after construction, which is what `main.py` does — never stacks wrappers.
    """
    ok = install_interaction_guards()
    if client is not None:
        ok = guard_client(client) and ok
    return ok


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
    #     through (`_from_interaction` -> `wrapper` -> `_call`). The tree's own
    #     `interaction_check` is *not* skipped — `_call` awaits it before
    #     branching on autocomplete — but it is an overridable per-tree method,
    #     so anything that replaces it would drop the gate. `_call` cannot be
    #     bypassed that way.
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
    #     `_scheduled_task` DOES honour `interaction_check` in 2.7.1; the gate
    #     is here because that check is per-view/per-modal code a cog can
    #     override, while the task itself cannot be bypassed.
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
    #
    #     Patching `discord.Client.dispatch` is NOT sufficient, and assuming it
    #     is was a real bypass. `ConnectionState.__init__` captures a *bound
    #     method* (`ConnectionState(dispatch=self.dispatch, ...)` in
    #     `Client._get_state`) at client-construction time, and
    #     `application/client.py` then reads `state.dispatch` directly. A bound
    #     method holds its `__func__` from the moment it was created, so a
    #     later class-level assignment never changes what an already-built
    #     connection calls.
    #
    #     The exact class also matters, and not in the obvious way. For the
    #     production client `commands.Bot` the MRO is
    #     ``Bot -> BotBase -> GroupMixin -> Generic -> Client``: `Bot` does NOT
    #     define `dispatch`, `BotBase` does, so the connection holds
    #     `BotBase.dispatch.__func__`. Patching only `Client` — the natural
    #     guess — leaves the real bot unguarded even when the client is built
    #     afterwards. Hence `_dispatch_classes()` walks the MRO.
    #
    #     So every class that can supply the dispatch method is patched, and
    #     each is patched *before* any client is constructed (`main.py` installs
    #     before `commands.Bot(...)` runs). `guard_client` covers a client that
    #     already exists.
    for cls in _dispatch_classes():
        current_dispatch = cls.__dict__.get("dispatch")
        if current_dispatch is None:
            # Inherits its dispatch from a class already handled above; wrapping
            # it here would double-gate the same call.
            continue
        if _is_gated(current_dispatch):
            continue
        wrapper = _mark_gated(_make_dispatch_wrapper(current_dispatch))
        setattr(wrapper, "__wrapped_original__", current_dispatch)
        cls.dispatch = wrapper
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
    "boot_guards",
    "denied_already",
    "guard_client",
    "install_interaction_guards",
    "installation_context",
    "log_rejection",
    "owner_of",
    "reset_verdict_cache",
)
