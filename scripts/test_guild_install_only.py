#!/usr/bin/env python3
"""Guild-Install-only enforcement — regression tests.

Verifies that a User Install (personal-account installation) can never reach
Nero's server features, while legitimate Guild Install traffic keeps working,
across *every* interaction entry point:

  * slash commands and context-menu commands
  * autocomplete (which never reaches ``CommandTree.interaction_check``)
  * buttons and select menus
  * modal submissions
  * raw ``on_interaction`` listeners (custom-id fallback dispatchers)

and that blocked interactions produce no side effects.

The interaction doubles subclass the real :class:`discord.Interaction` so that
``isinstance`` checks and ``__slots__`` behave exactly as in production, and
they override only the read-only properties (``client``/``response``) that a
live gateway payload would fill in. The dispatch hooks under test are the real
ones installed by ``utils.security_gate.install_interaction_guards()``.

Run directly:  python scripts/test_guild_install_only.py
Or with pytest: pytest -q scripts/test_guild_install_only.py
"""
import asyncio
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Self-contained: this suite must run with no production secrets and no
# externally configured owner/developer IDs. `database.py` refuses to import
# without OWNER_ID (a deliberate security change — there is no hardcoded
# fallback), and the side-effect test imports it transitively through
# `reward_engine`. These are throwaway values that exist only inside this
# process; `setdefault` means a real environment is never overridden.
os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("SECRET_KEY",
                      "testsecretkey0123456789abcdef0123456789")

import discord  # noqa: E402

from utils.security_gate import (  # noqa: E402
    DENIAL_DM,
    DENIAL_GUILD,
    REASON_CONTEXT_MALFORMED,
    REASON_CONTEXT_MISSING,
    REASON_FOREIGN_GUILD,
    REASON_MEMBERSHIP_UNVERIFIABLE,
    REASON_NO_GUILD,
    REASON_NOT_MEMBER,
    REASON_USER_INSTALL_ONLY,
    enforce_interaction,
    evaluate_interaction_context,
    install_interaction_guards,
    installation_context,
    reset_verdict_cache,
)

GUILD = 900001
OTHER_GUILD = 900002
USER = 500001
BOT_ID = 1234567890

# What Discord actually sends in `authorizing_integration_owners`.
GUILD_ONLY = {"0": str(GUILD)}
USER_ONLY = {"1": str(USER)}
BOTH = {"0": str(GUILD), "1": str(USER)}
FOREIGN = {"0": str(OTHER_GUILD), "1": str(USER)}


# ─── doubles ────────────────────────────────────────────────────────────────

_MALFORMED = "malformed"


def _normalise(raw):
    """Mimic discord.py's `_from_data` normalisation, plus a sign for junk.

    `Interaction._integration_owners` is built with
    ``{int(k): int(v) for ...}``, so a non-numeric value raises *inside
    discord.py* and the interaction never reaches application code at all.
    Production therefore never sees that shape; to test our own reader's
    fail-closed branch we hand it the same junk with a marker instead.
    """
    try:
        return {int(k): int(v) for k, v in raw.items()}
    except (TypeError, ValueError):
        return _MALFORMED

class _Response:
    def __init__(self):
        self.sent = []
        self._done = False

    def is_done(self):
        return self._done

    async def send_message(self, content, ephemeral=False, **kwargs):
        self.sent.append({"content": content, "ephemeral": ephemeral})
        self._done = True

    async def defer(self, **kwargs):
        self._done = True


class Interaction(discord.Interaction):
    """Real Interaction subclass; read-only properties filled in like a payload."""

    def __init__(self, owners=GUILD_ONLY, *, guild_id=GUILD, iid=None, itype=2,
                 member=True, unavailable=False, roles=(1,), client=True):
        self.id = _new_id() if iid is None else iid
        self.type = discord.InteractionType(itype)
        self.guild_id = guild_id
        self.user = SimpleNamespace(id=USER, bot=False)
        self.data = {"name": "shop"}
        self.command = None
        self.command_failed = False
        # discord.py normalises the wire payload to `{int: int}` in
        # `_from_data`; mirror that exactly so the doubles exercise the real
        # reader rather than a JSON-shaped stand-in.
        if isinstance(owners, dict):
            self._owners = _normalise(owners)
        else:
            self._owners = owners
        guild = SimpleNamespace(id=guild_id, unavailable=unavailable, roles=list(roles))
        self._guild_obj = guild if member else None
        self._client_ok = client
        self._response_obj = _Response()

    @property
    def _integration_owners(self):
        return self._owners

    @property
    def client(self):
        if not self._client_ok:
            return None
        guild = self._guild_obj
        return SimpleNamespace(
            get_guild=lambda gid, _g=guild: _g if (guild is not None and gid == _g.id) else None
        )

    @property
    def response(self):
        return self._response_obj

    # convenience
    @property
    def replies(self):
        return self._response_obj.sent


# Side-effect sentinel: any callback that runs appends here.
SIDE_EFFECTS = []


_NEXT_ID = 1000


def _new_id():
    """A fresh id per double — Discord interaction ids are globally unique, so
    reusing one in a test would (correctly) hit the one-interaction memo."""
    global _NEXT_ID
    _NEXT_ID += 1
    return _NEXT_ID


def _reset():
    SIDE_EFFECTS.clear()
    reset_verdict_cache()


install_interaction_guards()


# ─── 1. the policy itself ───────────────────────────────────────────────────

class PolicyTests(unittest.TestCase):
    """`evaluate_interaction_context` — the pure decision."""

    def setUp(self):
        _reset()

    def test_user_install_only_with_guild_id_is_rejected(self):
        # The incident: a user-installed app invoked in a server Nero was never
        # added to. A guild_id is present, but only a USER authorization is.
        allowed, reason = evaluate_interaction_context(
            Interaction(USER_ONLY, member=False))
        self.assertFalse(allowed)
        self.assertEqual(reason, REASON_USER_INSTALL_ONLY)

    def test_user_install_only_even_where_bot_is_a_member(self):
        # Even if Nero happens to be in the guild, a User-Install authorization
        # is not a Guild Install and must not be treated as one.
        allowed, reason = evaluate_interaction_context(Interaction(USER_ONLY, member=True))
        self.assertFalse(allowed)
        self.assertEqual(reason, REASON_USER_INSTALL_ONLY)

    def test_valid_guild_install_and_member_is_allowed(self):
        allowed, reason = evaluate_interaction_context(Interaction(GUILD_ONLY))
        self.assertTrue(allowed, reason)
        self.assertEqual(reason, "ok")

    def test_both_installations_uses_the_guild_authorization(self):
        # Regression guard for the exclusivity mistake: `is_user_integration()`
        # is True here too, but a valid GUILD authorization exists and wins.
        it = Interaction(BOTH)
        self.assertTrue(it.is_user_integration())
        self.assertTrue(it.is_guild_integration())
        allowed, reason = evaluate_interaction_context(it)
        self.assertTrue(allowed, f"a valid Guild Install must not be rejected: {reason}")

    def test_guild_authorization_for_another_guild_is_rejected(self):
        allowed, reason = evaluate_interaction_context(Interaction(FOREIGN))
        self.assertFalse(allowed)
        self.assertEqual(reason, REASON_FOREIGN_GUILD)

    def test_missing_authorization_metadata_is_rejected(self):
        allowed, reason = evaluate_interaction_context(Interaction(None))
        self.assertFalse(allowed)
        self.assertEqual(reason, REASON_CONTEXT_MISSING)

    def test_empty_authorization_metadata_is_rejected(self):
        allowed, reason = evaluate_interaction_context(Interaction({}))
        self.assertFalse(allowed)
        self.assertEqual(reason, REASON_CONTEXT_MALFORMED)

    def test_malformed_authorization_metadata_is_rejected(self):
        for bad in (
            {"x": "y"},                 # unknown installation type
            {"0": "not-a-number"},      # unparseable owner
            {"0": "0"},                 # zero/negative owner id
            {"0": None},
            "not-a-dict",
            [("0", GUILD)],
        ):
            with self.subTest(bad=bad):
                allowed, reason = evaluate_interaction_context(Interaction(bad))
                self.assertFalse(allowed)
                self.assertEqual(reason, REASON_CONTEXT_MALFORMED)

    def test_dm_context_is_rejected(self):
        it = Interaction(BOTH, guild_id=None)
        it.guild_id = None
        allowed, reason = evaluate_interaction_context(it)
        self.assertFalse(allowed)
        self.assertEqual(reason, REASON_NO_GUILD)

    def test_zero_or_negative_or_bool_guild_id_is_rejected(self):
        for gid in (0, -1, True):
            with self.subTest(guild_id=gid):
                it = Interaction({"0": GUILD if gid is True else gid}, guild_id=gid)
                allowed, _ = evaluate_interaction_context(it)
                self.assertFalse(allowed)

    def test_bot_not_a_member_is_rejected(self):
        allowed, reason = evaluate_interaction_context(Interaction(GUILD_ONLY, member=False))
        self.assertFalse(allowed)
        self.assertEqual(reason, REASON_NOT_MEMBER)

    def test_unavailable_guild_is_rejected(self):
        allowed, reason = evaluate_interaction_context(
            Interaction(GUILD_ONLY, unavailable=True))
        self.assertFalse(allowed)
        self.assertEqual(reason, REASON_MEMBERSHIP_UNVERIFIABLE)

    def test_stub_guild_without_roles_is_rejected(self):
        allowed, reason = evaluate_interaction_context(Interaction(GUILD_ONLY, roles=()))
        self.assertFalse(allowed)
        self.assertEqual(reason, REASON_MEMBERSHIP_UNVERIFIABLE)

    def test_no_client_is_rejected(self):
        allowed, _ = evaluate_interaction_context(Interaction(GUILD_ONLY, client=False))
        self.assertFalse(allowed)

    def test_audit_label_never_raises(self):
        for owners in (GUILD_ONLY, USER_ONLY, BOTH, FOREIGN, None, {}, "junk"):
            with self.subTest(owners=owners):
                self.assertIsInstance(installation_context(Interaction(owners)), str)


# ─── 2. the single choke point ──────────────────────────────────────────────

class EnforceTests(unittest.IsolatedAsyncioTestCase):
    """`enforce_interaction` — denial message, memoisation, fail-closed."""

    def setUp(self):
        _reset()

    async def test_allowed_interaction_gets_no_reply(self):
        it = Interaction(GUILD_ONLY)
        self.assertTrue(await enforce_interaction(it))
        self.assertEqual(it.replies, [])

    async def test_rejection_sends_one_ephemeral_explanation(self):
        it = Interaction(USER_ONLY, member=False)
        self.assertFalse(await enforce_interaction(it))
        self.assertEqual(len(it.replies), 1)
        self.assertTrue(it.replies[0]["ephemeral"])
        self.assertEqual(it.replies[0]["content"], DENIAL_GUILD)
        self.assertIn("administrator", it.replies[0]["content"])

    async def test_dm_rejection_explains_dm_restriction(self):
        it = Interaction(BOTH, guild_id=None)
        it.guild_id = None
        self.assertFalse(await enforce_interaction(it))
        self.assertEqual(it.replies[0]["content"], DENIAL_DM)

    async def test_one_interaction_is_evaluated_and_answered_once(self):
        # The same interaction travels through several hooks in production; it
        # must not produce several audit lines or several replies.
        it = Interaction(USER_ONLY, iid=777, member=False)
        first = await enforce_interaction(it)
        second = await enforce_interaction(it)
        self.assertFalse(first)
        self.assertFalse(second)
        self.assertEqual(len(it.replies), 1)

    async def test_autocomplete_rejection_sends_no_message(self):
        it = Interaction(USER_ONLY, itype=4, member=False)
        self.assertFalse(await enforce_interaction(it))
        self.assertEqual(it.replies, [], "autocomplete cannot receive a message reply")

    async def test_broken_response_does_not_allow_execution(self):
        it = Interaction(USER_ONLY, member=False)

        def boom():
            raise RuntimeError("response destroyed")

        class BadResponse:
            is_done = staticmethod(boom)

            async def send_message(self, *a, **k):
                raise RuntimeError("cannot respond")

        it._response_obj = BadResponse()
        self.assertFalse(await enforce_interaction(it))

    async def test_gate_internal_error_fails_closed(self):
        class Exploding(Interaction):
            @property
            def _integration_owners(self):
                raise RuntimeError("corrupt payload")

        it = Exploding(GUILD_ONLY)
        self.assertFalse(await enforce_interaction(it))


# ─── 3. slash + context-menu + autocomplete ─────────────────────────────────

class ApplicationCommandTests(unittest.IsolatedAsyncioTestCase):
    """`CommandTree._call` — the seam every app command goes through.

    A stand-in for the real dispatch is installed *before* the guards so the
    wrapper under test wraps it; nothing here is a mock of the gate.
    """

    def setUp(self):
        _reset()

    async def asyncSetUp(self):
        _reset()
        self._original = discord.app_commands.CommandTree._call

        async def inner(self, interaction, /):
            SIDE_EFFECTS.append("dispatched")

        discord.app_commands.CommandTree._call = inner
        install_interaction_guards()
        self._wrapped = discord.app_commands.CommandTree._call

    async def asyncTearDown(self):
        discord.app_commands.CommandTree._call = self._original

    async def _run(self, interaction):
        await self._wrapped(None, interaction)

    async def test_slash_user_install_only_blocked(self):
        it = Interaction(USER_ONLY, itype=2, member=False)
        it.command = SimpleNamespace(qualified_name="shop")
        await self._run(it)
        self.assertEqual(SIDE_EFFECTS, [], "a User-Install slash command reached the callback")
        self.assertTrue(it.command_failed)
        self.assertEqual(it.replies[0]["content"], DENIAL_GUILD)

    async def test_slash_guild_install_allowed(self):
        it = Interaction(GUILD_ONLY, itype=2)
        it.command = SimpleNamespace(qualified_name="shop")
        await self._run(it)
        self.assertEqual(SIDE_EFFECTS, ["dispatched"])
        self.assertFalse(it.command_failed)
        self.assertEqual(it.replies, [])

    async def test_context_menu_user_install_only_blocked(self):
        it = Interaction(USER_ONLY, itype=2, member=False)
        it.command = SimpleNamespace(qualified_name="Give Coins")
        it.data = {"name": "Give Coins", "type": 2}
        await self._run(it)
        self.assertEqual(SIDE_EFFECTS, [])
        self.assertTrue(it.command_failed)

    async def test_autocomplete_user_install_only_blocked(self):
        # Regression guard: autocomplete returns before the tree's own
        # interaction_check, so the gate must cover this seam independently.
        it = Interaction(USER_ONLY, itype=4, member=False)
        it.command = SimpleNamespace(qualified_name="shop")
        await self._run(it)
        self.assertEqual(SIDE_EFFECTS, [], "autocomplete reached its DB-backed callback")
        self.assertTrue(it.command_failed)
        self.assertEqual(it.replies, [], "autocomplete must not be answered with a message")

    async def test_autocomplete_guild_install_allowed(self):
        it = Interaction(GUILD_ONLY, itype=4)
        it.command = SimpleNamespace(qualified_name="shop")
        await self._run(it)
        self.assertEqual(SIDE_EFFECTS, ["dispatched"])

    async def test_both_installations_dispatch_once(self):
        it = Interaction(BOTH, itype=2)
        it.command = SimpleNamespace(qualified_name="inventory")
        await self._run(it)
        self.assertEqual(SIDE_EFFECTS, ["dispatched"], "must dispatch exactly once")


# ─── 4. buttons, selects, modals ────────────────────────────────────────────

class _CountingView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="A", custom_id="gated_btn")
    async def a_button(self, interaction, button):
        SIDE_EFFECTS.append("button")


class _CountingSelect(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.select(
        custom_id="gated_select",
        placeholder="pick",
        options=[discord.SelectOption(label="one", value="1")],
    )
    async def a_select(self, interaction, select):
        SIDE_EFFECTS.append("select")


class _CountingModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="t", timeout=None)
        self.submitted = False

    async def on_submit(self, interaction):
        SIDE_EFFECTS.append("modal")
        self.submitted = True


class ComponentTests(unittest.IsolatedAsyncioTestCase):
    """The `_scheduled_task` coroutines that actually run the callbacks."""

    def setUp(self):
        _reset()

    async def asyncSetUp(self):
        _reset()

    async def _click(self, view, interaction, component_type):
        item = next(c for c in view.children
                    if isinstance(c, component_type))
        await view._scheduled_task(item, interaction)

    async def test_button_user_install_only_blocked(self):
        view = _CountingView()
        it = Interaction(USER_ONLY, itype=3, member=False)
        await self._click(view, it, discord.ui.Button)
        self.assertEqual(SIDE_EFFECTS, [], "a User-Install button ran its callback")
        self.assertEqual(it.replies[0]["content"], DENIAL_GUILD)

    async def test_button_guild_install_allowed(self):
        view = _CountingView()
        it = Interaction(GUILD_ONLY, itype=3)
        await self._click(view, it, discord.ui.Button)
        self.assertEqual(SIDE_EFFECTS, ["button"])
        self.assertEqual(it.replies, [])

    async def test_select_user_install_only_blocked(self):
        view = _CountingSelect()
        it = Interaction(USER_ONLY, itype=3, member=False)
        it.data = {"custom_id": "gated_select", "values": ["1"]}
        await self._click(view, it, discord.ui.Select)
        self.assertEqual(SIDE_EFFECTS, [])

    async def test_select_guild_install_allowed(self):
        view = _CountingSelect()
        it = Interaction(GUILD_ONLY, itype=3)
        it.data = {"custom_id": "gated_select", "values": ["1"]}
        await self._click(view, it, discord.ui.Select)
        self.assertEqual(SIDE_EFFECTS, ["select"])

    async def test_modal_user_install_only_blocked(self):
        modal = _CountingModal()
        it = Interaction(USER_ONLY, itype=5, member=False)
        await modal._scheduled_task(it, [], SimpleNamespace())
        self.assertEqual(SIDE_EFFECTS, [], "a User-Install modal submission was processed")
        self.assertFalse(modal.submitted)
        self.assertEqual(it.replies[0]["content"], DENIAL_GUILD)

    async def test_modal_guild_install_allowed(self):
        modal = _CountingModal()
        it = Interaction(GUILD_ONLY, itype=5)
        await modal._scheduled_task(it, [], SimpleNamespace())
        self.assertEqual(SIDE_EFFECTS, ["modal"])
        self.assertTrue(modal.submitted)

    async def test_view_override_cannot_bypass(self):
        """A view whose own interaction_check returns True can't reopen the gate."""
        class Permissive(discord.ui.View):
            def __init__(self):
                super().__init__(timeout=None)

            async def interaction_check(self, interaction, /):
                return True

            @discord.ui.button(label="B", custom_id="permissive_btn")
            async def b(self, interaction, button):
                SIDE_EFFECTS.append("bypass")

        view = Permissive()
        it = Interaction(USER_ONLY, itype=3, member=False)
        await self._click(view, it, discord.ui.Button)
        self.assertEqual(SIDE_EFFECTS, [], "a permissive interaction_check bypassed the gate")


# ─── 5. raw on_interaction listeners ────────────────────────────────────────

class _ListenerClient(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.none())
        self.seen = []

    async def on_interaction(self, interaction):
        self.seen.append(interaction.id)
        SIDE_EFFECTS.append("listener")


class DispatchListenerTests(unittest.IsolatedAsyncioTestCase):
    """The `on_interaction` event used by the custom-id fallback dispatchers."""

    def setUp(self):
        _reset()

    async def asyncSetUp(self):
        _reset()
        self.client = _ListenerClient()
        self.client.loop = asyncio.get_running_loop()
        # Nero really is a member of GUILD.
        self.client._connection._guilds = {
            GUILD: SimpleNamespace(id=GUILD, unavailable=False, roles=[1])
        }

    def _interaction(self, owners, iid):
        it = Interaction(owners, iid=iid)
        it._client = self.client
        return it

    async def _dispatch(self, it):
        # What ConnectionState captured at construction time.
        self.client.dispatch("interaction", it)
        await asyncio.sleep(0.01)

    async def test_user_install_only_listener_suppressed(self):
        await self._dispatch(self._interaction(USER_ONLY, 11))
        self.assertEqual(self.client.seen, [])
        self.assertEqual(SIDE_EFFECTS, [])

    async def test_guild_install_listener_runs(self):
        await self._dispatch(self._interaction(BOTH, 12))
        self.assertEqual(self.client.seen, [12])

    async def test_missing_metadata_listener_suppressed(self):
        await self._dispatch(self._interaction(None, 13))
        self.assertEqual(self.client.seen, [])

    async def test_other_events_are_unaffected(self):
        fired = []

        class Other(discord.Client):
            def __init__(self):
                super().__init__(intents=discord.Intents.none())

            async def on_message(self, message):
                fired.append(message)

        client = Other()
        client.loop = asyncio.get_running_loop()
        client.dispatch("message", SimpleNamespace(id=1))
        await asyncio.sleep(0.01)
        self.assertEqual(len(fired), 1, "the dispatch filter must only touch 'interaction'")


# ─── 6. no side effects on rejection ────────────────────────────────────────

class NoSideEffectTests(unittest.IsolatedAsyncioTestCase):
    """A blocked interaction must not write anything, anywhere."""

    def setUp(self):
        _reset()

    async def test_blocked_interaction_performs_no_database_or_role_work(self):
        import importlib

        calls = []

        class Recorder:
            """Stands in for the data layer; any call is a side effect."""

            def __getattr__(self, name):
                def record(*args, **kwargs):
                    calls.append(name)
                    return None
                return record

        # Patch the modules a callback would plausibly touch. The gate runs
        # before any of them, so none may be called.
        touched = {}
        from utils import reward_engine, timed_ownership

        for mod_name, attr in (
            ("utils.timed_ownership", "reconcile_role_retentions"),
            ("utils.timed_ownership", "cleanup_expired_holdings"),
            ("utils.reward_engine", "give_reward"),
        ):
            mod = importlib.import_module(mod_name)
            touched[(mod, attr)] = getattr(mod, attr)
            setattr(mod, attr, Recorder())
        try:
            it = Interaction(USER_ONLY, iid=4242, member=False)
            self.assertFalse(await enforce_interaction(it))
            self.assertEqual(calls, [], f"a blocked interaction performed work: {calls}")
            self.assertEqual(len(it.replies), 1)
        finally:
            for (mod, attr), original in touched.items():
                setattr(mod, attr, original)


# ─── 7. the synced command payload ──────────────────────────────────────────

class SyncedPayloadTests(unittest.TestCase):
    """Second, independent layer: the command definitions Nero publishes.

    The runtime gate is what refuses a User-Install invocation; this layer
    stops the option being offered at all. Both are needed, so both are tested.
    """

    @classmethod
    def setUpClass(cls):
        import ast
        import inspect

        # Load `NeroCommandTree` from main.py without importing main.py (it
        # validates DISCORD_TOKEN and starts a bot at module scope).
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py")
        source = open(path, encoding="utf-8").read()
        tree_ast = ast.parse(source)
        node = next(n for n in tree_ast.body
                    if isinstance(n, ast.ClassDef) and n.name == "NeroCommandTree")
        module = ast.Module(body=[node], type_ignores=[])
        namespace = {"discord": discord}
        exec(compile(module, path, "exec"), namespace)
        cls.Tree = namespace["NeroCommandTree"]

        client = SimpleNamespace(
            http=object(),
            _connection=SimpleNamespace(_command_tree=None),
        )
        cls.tree = cls.Tree(client)

    def test_tree_pins_guild_install_only(self):
        installs = self.tree.allowed_installs
        self.assertTrue(installs.guild)
        self.assertFalse(installs.user, "User Install must not be offered")

    def test_tree_pins_guild_contexts_only(self):
        contexts = self.tree.allowed_contexts
        self.assertTrue(contexts.guild)
        self.assertFalse(contexts.dm_channel)
        self.assertFalse(contexts.private_channel)

    def test_synced_payload_serialises_guild_only(self):
        import discord.app_commands as ac

        command = ac.Command(name="shop_probe", description="probe", callback=lambda i: None)
        payload = command.to_dict(self.tree)
        # Discord's wire enum: 0 = GUILD install / GUILD context.
        self.assertEqual(payload.get("integration_types"), [0])
        self.assertEqual(payload.get("contexts"), [0])

    def test_every_command_in_the_codebase_inherits_the_default(self):
        """No cog overrides integration_types/contexts, so the tree default rules."""
        import re

        offender = []
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pattern = re.compile(r"allowed_(installs|contexts)\s*=")
        for dirpath, dirnames, filenames in os.walk(os.path.join(root, "cogs")):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for name in filenames:
                if not name.endswith(".py"):
                    continue
                full = os.path.join(dirpath, name)
                text = open(full, encoding="utf-8").read()
                for match in pattern.finditer(text):
                    offender.append(f"{os.path.relpath(full, root)}:{match.group(0)}")
        self.assertEqual(
            offender, [],
            "a command overrides the guild-install default and would be published "
            f"with a wider integration scope: {offender}")


# ─── 8. install idempotency ─────────────────────────────────────────────────

class GuardInstallationTests(unittest.TestCase):
    """`install_interaction_guards` must be safe to call from several entrypoints."""

    def test_repeated_calls_do_not_stack_wrappers(self):
        import utils.security_gate as sg

        before = discord.app_commands.CommandTree._call
        for _ in range(5):
            self.assertTrue(install_interaction_guards())
        after = discord.app_commands.CommandTree._call
        self.assertIs(before, after, "the gate was wrapped more than once")
        self.assertTrue(sg._is_gated(after))

    def test_a_replaced_hook_is_gated_again(self):
        """If something swaps the hook out, a later install must re-wrap it."""
        import utils.security_gate as sg

        original = discord.app_commands.CommandTree._call
        try:
            async def replacement(self, interaction, /):
                return None

            discord.app_commands.CommandTree._call = replacement
            self.assertFalse(sg._is_gated(replacement))
            install_interaction_guards()
            self.assertTrue(sg._is_gated(discord.app_commands.CommandTree._call))
        finally:
            discord.app_commands.CommandTree._call = original


# ─── 9. the REAL connection holds a gated dispatch ──────────────────────────
#
# These tests exercise the library's actual initialization rather than a
# stand-in, because that is where the bypass lived. `ConnectionState.__init__`
# captures a *bound* `dispatch` when the client is constructed, and
# `application/client.py` calls `state.dispatch` directly. A bound method keeps
# the `__func__` it was created with, so a class-level patch applied afterwards
# never reaches an existing client. The owning class is also not the obvious
# one: for `commands.Bot` the MRO is Bot -> BotBase -> ... -> Client, `Bot`
# does not define `dispatch`, and `BotBase` does.

class _BotInteraction(Interaction):
    """Fixture interaction whose `client` is a real `commands.Bot`.

    The base fixture answers `client.get_guild` from a stub. These tests need
    the real connection (that is the point), so the gate's membership check
    must see the client's actual guild cache.
    """

    def __init__(self, bot, owners, *, iid=None, itype=3):
        super().__init__(owners, iid=iid, itype=itype)
        self._bot = bot

    @property
    def client(self):
        return self._bot


class RealConnectionDispatchTests(unittest.IsolatedAsyncioTestCase):
    """The production client class, constructed the way `main.py` does it."""

    def setUp(self):
        _reset()

    async def asyncSetUp(self):
        _reset()
        import utils.security_gate as sg
        sg.boot_guards()

    def _bot(self):
        import discord.ext.commands as dcommands

        bot = dcommands.Bot(command_prefix="!", intents=discord.Intents.none())
        bot.loop = asyncio.get_running_loop()
        bot._connection.loop = bot.loop
        bot._connection._guilds = {
            GUILD: SimpleNamespace(id=GUILD, unavailable=False, roles=[1])}
        bot.seen = []

        async def _listen(interaction):
            bot.seen.append(interaction.id)

        bot.add_listener(_listen, "on_interaction")
        return bot

    def _dispatch(self, bot, owners, iid):
        it = _BotInteraction(bot, owners, iid=iid)
        bot._connection.dispatch("interaction", it)
        return it

    async def test_connection_holds_a_gate_wrapper(self):
        import utils.security_gate as sg

        bot = self._bot()
        held = bot._connection.dispatch
        self.assertIs(getattr(held, "__func__", None),
                      getattr(held, "__func__", None))
        self.assertTrue(
            getattr(held, "__func__", None) is not None,
            "the connection must hold a bound method")
        # The captured function must be one of the gated wrappers, not the
        # original library implementation.
        self.assertTrue(sg._is_bound_dispatch_gated(held),
                        "connection captured an UNGATED dispatch method")

    async def test_user_install_only_never_reaches_the_listener(self):
        bot = self._bot()
        self._dispatch(bot, USER_ONLY, 901)
        await asyncio.sleep(0.02)
        self.assertEqual(bot.seen, [], "User-Install invocation was delivered")
        self.assertEqual(SIDE_EFFECTS, [])

    async def test_valid_guild_install_still_reaches_the_listener(self):
        bot = self._bot()
        self._dispatch(bot, BOTH, 902)
        await asyncio.sleep(0.02)
        self.assertEqual(bot.seen, [902])

    async def test_botbase_is_patched_not_only_client(self):
        """`commands.Bot` inherits dispatch from `BotBase`, not `Client`."""
        import utils.security_gate as sg

        owners = sg._dispatch_classes()
        for cls in owners:
            self.assertIn("dispatch", cls.__dict__)
            self.assertTrue(sg._is_gated(cls.__dict__["dispatch"]),
                            f"{cls.__name__}.dispatch is not gated")


class AlreadyBuiltClientTests(unittest.IsolatedAsyncioTestCase):
    """A client constructed BEFORE installation must still be gated.

    This is the exact sequence the independent audit reproduced, and the one
    the earlier version of this class missed: it called `guard_client` and
    asserted the listener was not reached, but never asserted the connection
    had actually been *rebound*. `_is_bound_dispatch_gated` used to treat a
    captured function matching `__wrapped_original__` as proof of gating —
    which is precisely what an ungated connection holds after the classes are
    patched — so `guard_client` returned early and the original `BotBase.dispatch`
    kept delivering User-Install events to cog and extra-event listeners.
    """

    def setUp(self):
        _reset()

    async def asyncSetUp(self):
        _reset()

    def _bot(self):
        import discord.ext.commands as dcommands

        bot = dcommands.Bot(command_prefix="!", intents=discord.Intents.none())
        bot.loop = asyncio.get_running_loop()
        bot._connection.loop = bot.loop
        bot._connection._guilds = {
            GUILD: SimpleNamespace(id=GUILD, unavailable=False, roles=[1])}
        bot.seen = []

        async def _listen(interaction):
            bot.seen.append(interaction.id)

        # add_listener is exactly the extra_events path a cog listener uses;
        # cogs/shop.py and cogs/reactionroles.py both register this way.
        bot.add_listener(_listen, "on_interaction")
        return bot

    def _dispatch(self, bot, owners, iid):
        it = _BotInteraction(bot, owners, iid=iid)
        bot._connection.dispatch("interaction", it)

    async def _with_pristine_classes(self, body):
        """Run `body` with genuinely ungated library classes."""
        import utils.security_gate as sg

        install_interaction_guards()
        saved = {cls: getattr(cls.__dict__["dispatch"], "__wrapped_original__",
                              cls.__dict__["dispatch"])
                 for cls in sg._dispatch_classes()}
        try:
            for cls, original in saved.items():
                cls.dispatch = original
            sg.reset_verdict_cache()
            await body(sg)
        finally:
            for cls, original in saved.items():
                cls.dispatch = original
            sg.boot_guards()

    async def test_boot_guards_rebinds_a_pre_existing_connection(self):
        """Construct first, then boot_guards(existing_bot) — the audited path."""
        async def body(sg):
            bot = self._bot()
            held = bot._connection.dispatch
            self.assertFalse(
                sg._is_bound_dispatch_gated(held),
                "the fixture is not reproducing the bug: the connection is "
                "already gated before the guards were installed")

            # The bypass, demonstrated before the fix is applied.
            self._dispatch(bot, USER_ONLY, 905)
            await asyncio.sleep(0.02)
            self.assertEqual(bot.seen, [905],
                             "expected the ungated connection to deliver")

            bot.seen.clear()
            sg.reset_verdict_cache()
            sg.boot_guards(bot)

            # The correction: the connection must be *rebound*, not merely
            # reported as gated.
            rebound = bot._connection.dispatch
            self.assertIsNot(rebound, held,
                             "boot_guards did not rebind the live connection")
            self.assertTrue(sg._is_bound_dispatch_gated(rebound),
                            "rebound dispatch is not a gate wrapper")

            self._dispatch(bot, USER_ONLY, 906)
            await asyncio.sleep(0.02)
            self.assertEqual(bot.seen, [],
                             "User-Install still reached an extra_event listener")

            sg.reset_verdict_cache()
            self._dispatch(bot, BOTH, 907)
            await asyncio.sleep(0.02)
            self.assertEqual(bot.seen, [907],
                             "valid Guild Install stopped working")

        await self._with_pristine_classes(body)

    async def test_guard_client_rebinds_directly(self):
        async def body(sg):
            bot = self._bot()
            held = bot._connection.dispatch
            sg.guard_client(bot)
            self.assertIsNot(bot._connection.dispatch, held,
                             "guard_client did not rebind the connection")
            self._dispatch(bot, USER_ONLY, 910)
            await asyncio.sleep(0.02)
            self.assertEqual(bot.seen, [])

        await self._with_pristine_classes(body)

    async def test_rebinding_does_not_stack(self):
        async def body(sg):
            bot = self._bot()
            sg.boot_guards(bot)
            first = bot._connection.dispatch
            for _ in range(5):
                sg.boot_guards(bot)
                sg.guard_client(bot)
            self.assertIs(bot._connection.dispatch, first,
                          "repeated installation stacked a second wrapper")
            # ...and it still enforces after all of that.
            sg.reset_verdict_cache()
            self._dispatch(bot, USER_ONLY, 920)
            await asyncio.sleep(0.02)
            self.assertEqual(bot.seen, [])

        await self._with_pristine_classes(body)

    async def test_a_captured_original_is_not_mistaken_for_a_gate(self):
        """The precise identity bug, at the function that had it."""
        import utils.security_gate as sg

        install_interaction_guards()
        gated_cls = next(cls for cls in sg._dispatch_classes()
                         if sg._is_gated(cls.__dict__.get("dispatch")))
        captured = getattr(gated_cls.__dict__["dispatch"], "__wrapped_original__")
        self.assertIsNotNone(captured)
        # A bound method over the *original* is what an ungated connection
        # holds; it must never be reported as gated.
        bound_original = SimpleNamespace(
            __func__=captured, is_gate_wrapper=False)
        self.assertFalse(sg._is_bound_dispatch_gated(bound_original),
                         "an ungated connection was reported as gated")


# ─── 10. denial delivery ────────────────────────────────────────────────────

class DenialDeliveryTests(unittest.IsolatedAsyncioTestCase):
    """A blocked component must be *told* why, exactly once.

    The original bug: `Client.dispatch` evaluated the interaction first and
    cached `False`; every later hook then returned from the memo before it
    could reply, so a blocked button click showed only the generic
    "This interaction failed".
    """

    def setUp(self):
        _reset()

    async def asyncSetUp(self):
        _reset()
        import utils.security_gate as sg
        sg.boot_guards()

    def _bot(self):
        import discord.ext.commands as dcommands

        bot = dcommands.Bot(command_prefix="!", intents=discord.Intents.none())
        bot.loop = asyncio.get_running_loop()
        bot._connection.loop = bot.loop
        bot._connection._guilds = {
            GUILD: SimpleNamespace(id=GUILD, unavailable=False, roles=[1])}
        sg = __import__("utils.security_gate", fromlist=["guard_client"])
        sg.guard_client(bot)
        return bot

    async def test_blocked_component_gets_exactly_one_denial(self):
        bot = self._bot()
        it = _BotInteraction(bot, USER_ONLY, iid=920, itype=3)
        # 1) the sync dispatch hook sees it first and caches the rejection
        bot._connection.dispatch("interaction", it)
        self.assertEqual(len(it.response.sent), 0,
                         "the sync hook must not answer")
        # 2) the component's scheduled task runs later
        import utils.security_gate as sg
        self.assertFalse(await sg.enforce_interaction(it))
        self.assertEqual(len(it.response.sent), 1,
                         "blocked component received no denial")
        # 3) any further hook must not repeat it
        await sg.enforce_interaction(it)
        await sg.enforce_interaction(it)
        self.assertEqual(len(it.response.sent), 1,
                         "denial was sent more than once")

    async def test_denial_is_ephemeral_and_explains(self):
        import utils.security_gate as sg

        it = Interaction(USER_ONLY, iid=921, itype=3)
        self.assertFalse(await sg.enforce_interaction(it))
        sent = it.response.sent[0]
        self.assertTrue(sent["ephemeral"])
        self.assertIn("server", sent["content"].lower())

    async def test_select_and_modal_also_denied_once(self):
        import utils.security_gate as sg

        bot = self._bot()
        for index, itype in enumerate((3, 5), start=1):
            sg.reset_verdict_cache()
            it = _BotInteraction(bot, USER_ONLY, iid=930 + index, itype=itype)
            self.assertFalse(await sg.enforce_interaction(it))
            self.assertEqual(len(it.response.sent), 1,
                             f"type {itype} not denied exactly once")

    async def test_autocomplete_fails_closed_without_responding(self):
        """Type 4 has no message response; attempting one is an API error."""
        import utils.security_gate as sg

        it = Interaction(USER_ONLY, iid=940, itype=4)
        self.assertFalse(await sg.enforce_interaction(it))
        self.assertEqual(list(it.response.sent), [],
                         "a message response was attempted for autocomplete")

    async def test_allowed_component_is_not_denied(self):
        import utils.security_gate as sg

        it = Interaction(BOTH, iid=950, itype=3)
        self.assertTrue(await sg.enforce_interaction(it))
        self.assertEqual(list(it.response.sent), [])

    async def test_a_failing_response_cannot_allow_execution(self):
        """If answering raises, the gate must still deny."""
        import utils.security_gate as sg

        class Exploding:
            def is_done(self):
                return False

            async def send_message(self, *a, **k):
                raise RuntimeError("interaction already acknowledged")

        it = Interaction(USER_ONLY, iid=960, itype=3)
        it._response_obj = Exploding()  # fixture's backing attribute
        self.assertFalse(await sg.enforce_interaction(it))


# ─── 11. bounded verdict memory ─────────────────────────────────────────────

class VerdictCacheBoundTests(unittest.IsolatedAsyncioTestCase):
    """The dispatch hook is the one writer that cannot await — and it used to
    be the one writer that ignored `_VERDICT_CACHE_LIMIT`. A flood of
    dispatch-only rejections (autocomplete, and any component whose view has
    already gone away) grew the dict without bound."""

    def setUp(self):
        _reset()

    async def asyncSetUp(self):
        _reset()
        import utils.security_gate as sg
        sg.boot_guards()
        self.bot = _RealBot()
        self.bot._connection._guilds = {
            GUILD: SimpleNamespace(id=GUILD, unavailable=False, roles=[1])}

    def _reject(self, iid):
        it = _BotInteraction(self.bot, USER_ONLY, iid=iid)
        self.bot._connection.dispatch("interaction", it)

    async def test_five_thousand_dispatch_only_rejections_stay_bounded(self):
        import utils.security_gate as sg

        limit = sg._VERDICT_CACHE_LIMIT
        for n in range(5000):
            self._reject(50_000_000 + n)
        self.assertLessEqual(
            len(sg._verdicts), limit,
            f"verdict cache grew past its limit: {len(sg._verdicts)} > {limit}")
        self.assertLessEqual(len(sg._denied), limit,
                             "denied set grew past the limit")

    async def test_eviction_never_lets_a_rejected_callback_through(self):
        seen = []

        async def _listen(interaction):
            seen.append(interaction.id)

        self.bot.add_listener(_listen, "on_interaction")
        for n in range(5000):
            self._reject(60_000_000 + n)
        await asyncio.sleep(0.05)
        self.assertEqual(seen, [],
                         "a rejected interaction reached a listener")

    async def test_still_rejects_after_eviction_churn(self):
        import utils.security_gate as sg

        for n in range(5000):
            self._reject(70_000_000 + n)
        it = _BotInteraction(self.bot, USER_ONLY, iid=999_001)
        self.assertFalse(await sg.enforce_interaction(it))


def _RealBot():
    """A real `commands.Bot` wired for the dispatch path in tests."""
    import discord.ext.commands as dcommands

    bot = dcommands.Bot(command_prefix="!", intents=discord.Intents.none())
    bot.loop = asyncio.get_running_loop()
    bot._connection.loop = bot.loop
    return bot


if __name__ == "__main__":
    unittest.main(verbosity=2)
