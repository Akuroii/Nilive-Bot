"""P0 security regression tests: block Unauthorized User-Install execution.

Run: python tests/test_interaction_security.py

Proves the acceptance condition end to end:

  1. User Install in an external guild is rejected before command execution.
  2. Previously authorized User Install invocations are rejected (real
     ``discord.Interaction`` objects, discord.py 2.7.1 semantics).
  3. User Install is rejected even when the bot is also present in the guild.
  4. Guild Install in an actual bot guild works for ordinary members.
  5. A guild interaction without actual bot membership is rejected
     (including partial "stub" guild cache objects).
  6. DM / private / missing / ambiguous contexts are rejected (fail-closed).
  7. Existing toggles, role restrictions, cooldowns keep working.
  8. Component callbacks (views, modals, items, custom-id listeners) cannot
     bypass the policy.
  9. Rejected interactions touch the database zero times.
 10. Allowlist / blocklist policy behavior is enforced and intact.

Discord is never contacted; interactions are faithful stand-ins implementing
the exact discord.py 2.7.1 contract the gate consumes (see FakeInteraction).
"""
import asyncio
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_TMP = tempfile.mkdtemp(prefix="nilive-secgate-")
os.environ["OWNER_ID"] = "704453350384730237"
os.environ["DEV_ID"] = "555000111222333"
os.environ["SECRET_KEY"] = "secgate-test-secret-0123456789abcdef0123456789abcdef"
os.environ["DATABASE_PATH"] = os.path.join(_TMP, "secgate.db")
os.environ["DISCORD_TOKEN"] = "test.token.value-with-no-credential"
for _var in ("ALLOWED_GUILD_IDS", "GUILD_ALLOWLIST_MODE"):
    os.environ.pop(_var, None)

import aiosqlite  # noqa: E402
import discord  # noqa: E402

import main  # noqa: E402  — real bot, real NeroCommandTree, installs UI gates
from database import DB_PATH, init_db  # noqa: E402
from utils import guild_allowlist, security_gate as sg  # noqa: E402
from utils.command_gating import _command_cooldowns  # noqa: E402

GUILD = 8101
OTHER_GUILD = 8102
EXTERNAL_GUILD = 999999
USER = 4242
OWNER_ID = 999

asyncio.run(init_db())

PROBE_RUNS = []


@main.bot.tree.command(name="sec_probe", description="P0 gate probe command")
async def _sec_probe(interaction):
    PROBE_RUNS.append(interaction)


# ─── Fakes mirroring the discord.py 2.7.1 contract ──────────────────────────

class FakeResponse:
    def __init__(self):
        self.sent = []
        self._done = False

    def is_done(self):
        return self._done

    async def send_message(self, content=None, *, ephemeral=False, **kwargs):
        self.sent.append((content, ephemeral))
        self._done = True


def make_guild(gid, *, unavailable=False, roles=True):
    return SimpleNamespace(
        id=int(gid),
        unavailable=unavailable,
        roles=[SimpleNamespace(id=int(gid))] if roles else [],
        owner_id=OWNER_ID,
    )


class FakeClient:
    def __init__(self, guilds=()):
        self._guilds = {g.id: g for g in guilds}

    def get_guild(self, guild_id):
        return self._guilds.get(guild_id)


class FakeInteraction:
    """Stand-in with the exact helper semantics of discord.py 2.7.1:

    - is_guild_integration(): guild_id == authorizing_integration_owners[0]
    - is_user_integration():  user.id == authorizing_integration_owners[1]
    Both return exact ``bool``\ s; the payload field is absent -> {}.
    """

    def __init__(self, *, guild_id=None, user=None, client=None, owners=None,
                 itype=discord.InteractionType.application_command, data=None,
                 command=None, channel_id=100):
        self.guild_id = guild_id
        self.user = user if user is not None else SimpleNamespace(id=USER, roles=[])
        self.client = client
        self._owners = dict(owners or {})
        self.type = itype
        self.data = data if data is not None else {"name": "sec_probe", "type": 1}
        self.command = command
        self.channel_id = channel_id
        self.response = FakeResponse()
        self.followup = SimpleNamespace(send=AsyncMock())
        self.guild = client.get_guild(guild_id) if (client and guild_id) else None
        # Namespace (discord.py) reads interaction._state when building the
        # argument namespace; CommandTree._call reads command_failed.
        self._state = MagicMock()
        self.command_failed = False

    def is_user_integration(self):
        return self.user.id == self._owners.get(1)

    def is_guild_integration(self):
        if self.guild_id:
            return self.guild_id == self._owners.get(0)
        return False


def real_interaction(*, guild_id=None, owners=None, user_id=USER, client=None):
    """A real discord.Interaction built without a gateway (contract test)."""
    it = discord.Interaction.__new__(discord.Interaction)
    it.guild_id = guild_id
    it._integration_owners = dict(owners or {})
    it.user = SimpleNamespace(id=user_id, roles=[])
    it._client = client
    it.type = discord.InteractionType.application_command
    it.data = {"name": "balance", "type": 1}
    it.channel = None
    it.command_failed = False
    return it


class ConnectSpy:
    """Records every aiosqlite.connect() call while active."""

    def __enter__(self):
        self.calls = []
        self._orig = aiosqlite.connect
        calls, orig = self.calls, self._orig

        def spy(*args, **kwargs):
            calls.append(args)
            return orig(*args, **kwargs)

        aiosqlite.connect = spy
        return self

    def __exit__(self, *exc):
        aiosqlite.connect = self._orig
        return False


def authorized_ix(**kwargs):
    """Guild-Install double inside an actual bot guild (the allowed case)."""
    client = kwargs.pop("client", None) or FakeClient([make_guild(GUILD)])
    kwargs.setdefault("guild_id", GUILD)
    kwargs.setdefault("owners", {0: GUILD})
    return FakeInteraction(client=client, **kwargs)


class SecurityGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Every test starts from the default policy and an empty toggle row
        # for the probe command, so test ordering cannot leak state.
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM command_toggles WHERE command_name=?",
                ("sec_probe",))
            await db.commit()

    def setUp(self):
        guild_allowlist.get_config.cache_clear()
        _command_cooldowns.clear()
        for var in ("ALLOWED_GUILD_IDS", "GUILD_ALLOWLIST_MODE"):
            os.environ.pop(var, None)
        guild_allowlist.get_config.cache_clear()
        PROBE_RUNS.clear()

    def tearDown(self):
        for var in ("ALLOWED_GUILD_IDS", "GUILD_ALLOWLIST_MODE"):
            os.environ.pop(var, None)
        guild_allowlist.get_config.cache_clear()

    # ── 1. User Install in an external guild ───────────────────────────────

    async def test_user_install_in_external_guild_rejected_before_execution(self):
        # Bot is NOT in EXTERNAL_GUILD; the user authorized the app earlier.
        ix = FakeInteraction(
            guild_id=EXTERNAL_GUILD,
            owners={1: USER},                       # user install
            client=FakeClient([make_guild(GUILD)]),  # bot's real guilds only
            command=SimpleNamespace(qualified_name="sec_probe"),
        )
        buf = io.StringIO()
        with ConnectSpy() as spy, redirect_stdout(buf):
            allowed = await main.bot.tree.interaction_check(ix)
            await main.bot.tree._call(ix)

        self.assertFalse(allowed)
        self.assertEqual(spy.calls, [], "rejected interactions must not touch the database")
        self.assertEqual(PROBE_RUNS, [], "command callback must not run")
        self.assertTrue(ix.command_failed, "tree marks the interaction as failed")
        self.assertEqual(ix.response.sent, [(sg.DENIAL_MESSAGE, True)])
        log = buf.getvalue()
        self.assertIn("[SECURITY] REJECTED interaction", log)
        self.assertIn(f"user={USER}", log)
        self.assertIn(f"guild={EXTERNAL_GUILD}", log)
        self.assertIn("context=user_install", log)
        self.assertIn("reason=user_install", log)

    # ── 2. Previously authorized User Install (real discord.Interaction) ───

    async def test_previously_authorized_user_install_rejected_real_interaction(self):
        # User Install is disabled in the portal, but old authorizations keep
        # delivering authorizing_integration_owners={1: user} payloads.
        # The bot IS a member of the guild here — that must not matter.
        it = real_interaction(
            guild_id=GUILD,
            owners={1: USER},
            client=FakeClient([make_guild(GUILD)]),
        )
        # The real helpers behave exactly as verified against discord.py 2.7.1:
        self.assertTrue(it.is_user_integration())
        self.assertFalse(it.is_guild_integration())

        allowed, reason = sg.evaluate_interaction_context(it)
        self.assertFalse(allowed)
        self.assertEqual(reason, sg.REASON_USER_INSTALL)

        buf = io.StringIO()
        with redirect_stdout(buf):
            enforced = await sg.enforce_interaction(it)
        self.assertFalse(enforced)
        self.assertIn("reason=user_install", buf.getvalue())

    # ── 3. User Install rejected even with bot present in the guild ────────

    async def test_user_install_rejected_even_when_bot_is_in_the_guild(self):
        ix = FakeInteraction(
            guild_id=GUILD,
            owners={1: USER},
            client=FakeClient([make_guild(GUILD)]),   # full membership proof
            command=SimpleNamespace(qualified_name="sec_probe"),
        )
        buf = io.StringIO()
        with ConnectSpy() as spy, redirect_stdout(buf):
            allowed = await main.bot.tree.interaction_check(ix)
        self.assertFalse(allowed)
        self.assertEqual(spy.calls, [])
        self.assertIn("reason=user_install", buf.getvalue())
        self.assertEqual(ix.response.sent, [(sg.DENIAL_MESSAGE, True)])

    # ── 4. Guild Install in an actual bot guild works ──────────────────────

    async def test_guild_install_in_real_bot_guild_allows_ordinary_member(self):
        ix = authorized_ix(
            user=SimpleNamespace(id=USER, roles=[]),   # ordinary member
            command=SimpleNamespace(qualified_name="sec_probe"),
        )
        with ConnectSpy():
            allowed = await main.bot.tree.interaction_check(ix)
        self.assertTrue(allowed, "ordinary Guild-Install usage must keep working")

        # Full dispatch: the command callback actually executes.
        e2e = authorized_ix()
        await main.bot.tree._call(e2e)
        self.assertEqual(PROBE_RUNS, [e2e])
        self.assertFalse(getattr(e2e, "command_failed", False))

    # ── 5. Guild interaction without actual bot membership ─────────────────

    async def test_guild_interaction_without_membership_is_rejected(self):
        # (a) no guild in the bot's cache at all
        ix_missing = FakeInteraction(
            guild_id=GUILD, owners={0: GUILD}, client=FakeClient([]),
            command=SimpleNamespace(qualified_name="sec_probe"),
        )
        buf = io.StringIO()
        with ConnectSpy() as spy, redirect_stdout(buf):
            allowed = await main.bot.tree.interaction_check(ix_missing)
        self.assertFalse(allowed)
        self.assertEqual(spy.calls, [])
        self.assertIn(f"reason={sg.REASON_NOT_MEMBER}", buf.getvalue())

        # (b) cache stub created from a partial interaction payload
        #     (unavailable=False but no roles) is not proof of membership
        ix_stub = FakeInteraction(
            guild_id=GUILD, owners={0: GUILD},
            client=FakeClient([make_guild(GUILD, roles=False)]),
            command=SimpleNamespace(qualified_name="sec_probe"),
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            allowed = await main.bot.tree.interaction_check(ix_stub)
        self.assertFalse(allowed)
        self.assertIn(f"reason={sg.REASON_MEMBERSHIP_UNVERIFIABLE}", buf.getvalue())

        # (c) guild marked unavailable (outage) -> unverifiable, fail closed
        ix_unavail = FakeInteraction(
            guild_id=GUILD, owners={0: GUILD},
            client=FakeClient([make_guild(GUILD, unavailable=True)]),
            command=SimpleNamespace(qualified_name="sec_probe"),
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            allowed = await main.bot.tree.interaction_check(ix_unavail)
        self.assertFalse(allowed)
        self.assertIn(f"reason={sg.REASON_MEMBERSHIP_UNVERIFIABLE}", buf.getvalue())

    # ── 6. DM / private / missing / ambiguous contexts ─────────────────────

    async def test_dm_private_and_missing_or_ambiguous_contexts_rejected(self):
        cases = [
            # DM with a user-install authorization
            ("dm user install",
             FakeInteraction(guild_id=None, owners={1: USER},
                             client=FakeClient([make_guild(GUILD)]))),
            # DM / private channel with no integration metadata at all
            ("dm no owners",
             FakeInteraction(guild_id=None, owners={},
                             client=FakeClient([make_guild(GUILD)]))),
            # legacy/ambiguous payload: guild id present but no
            # authorizing_integration_owners field
            ("ambiguous owners",
             FakeInteraction(guild_id=GUILD, owners={},
                             client=FakeClient([make_guild(GUILD)]))),
            # guild id present but authorizing another guild
            ("foreign guild owner",
             FakeInteraction(guild_id=GUILD, owners={0: OTHER_GUILD},
                             client=FakeClient([make_guild(GUILD)]))),
        ]
        for label, ix in cases:
            with self.subTest(label):
                buf = io.StringIO()
                with ConnectSpy() as spy, redirect_stdout(buf):
                    allowed = await main.bot.tree.interaction_check(ix)
                self.assertFalse(allowed, label)
                self.assertEqual(spy.calls, [], label)
                self.assertIn("[SECURITY] REJECTED interaction", buf.getvalue(), label)
                self.assertEqual(ix.response.sent, [(sg.DENIAL_MESSAGE, True)], label)

        # autocomplete must be rejected without attempting a message response
        ac = FakeInteraction(
            guild_id=EXTERNAL_GUILD, owners={1: USER},
            client=FakeClient([]),
            itype=discord.InteractionType.autocomplete,
            data={"name": "sec_probe", "type": 1},
        )
        with redirect_stdout(io.StringIO()):
            allowed = await main.bot.tree.interaction_check(ac)
        self.assertFalse(allowed)
        self.assertEqual(ac.response.sent, [], "autocomplete gets no message response")

    # ── 7. Existing toggles / roles / cooldowns still work ─────────────────

    async def _seed_toggle(self, **columns):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM command_toggles WHERE guild_id=? AND command_name=?",
                (GUILD, "sec_probe"))
            cols = {"guild_id": GUILD, "command_name": "sec_probe", "enabled": 1}
            cols.update(columns)
            names = ", ".join(cols)
            marks = ", ".join("?" for _ in cols)
            await db.execute(
                f"INSERT INTO command_toggles ({names}) VALUES ({marks})",
                tuple(cols.values()))
            await db.commit()

    async def test_existing_toggles_roles_and_cooldowns_still_function(self):
        ix = authorized_ix(
            user=SimpleNamespace(id=USER, roles=[]),
            command=SimpleNamespace(qualified_name="sec_probe"),
        )

        # no row -> allowed (gate does not disturb the default)
        self.assertTrue(await main.bot.tree.interaction_check(ix))

        # disabled toggle -> refused with its configured message
        await self._seed_toggle(enabled=0, error_message="nope right now")
        ix.response = FakeResponse()
        self.assertFalse(await main.bot.tree.interaction_check(ix))
        self.assertEqual(ix.response.sent[0][0], "nope right now")

        # role whitelist
        await self._seed_toggle(enabled=1, enabled_roles="[555]")
        ix.response = FakeResponse()
        self.assertFalse(await main.bot.tree.interaction_check(ix))
        ix2 = authorized_ix(
            user=SimpleNamespace(id=USER, roles=[SimpleNamespace(id=555)]),
            command=SimpleNamespace(qualified_name="sec_probe"),
        )
        self.assertTrue(await main.bot.tree.interaction_check(ix2))

        # cooldown: first call allowed, immediate second call refused
        await self._seed_toggle(enabled=1, cooldown_seconds=60)
        _command_cooldowns.clear()
        ix3 = authorized_ix(
            user=SimpleNamespace(id=USER, roles=[]),
            command=SimpleNamespace(qualified_name="sec_probe"),
        )
        self.assertTrue(await main.bot.tree.interaction_check(ix3))
        ix3.response = FakeResponse()
        self.assertFalse(await main.bot.tree.interaction_check(ix3))
        self.assertIn("Slow down", ix3.response.sent[0][0])

        # owner-only
        await self._seed_toggle(enabled=1, owner_only=1)
        _command_cooldowns.clear()
        ix4 = authorized_ix(
            user=SimpleNamespace(id=USER, roles=[]),
            command=SimpleNamespace(qualified_name="sec_probe"),
        )
        self.assertFalse(await main.bot.tree.interaction_check(ix4))
        ix5 = authorized_ix(
            user=SimpleNamespace(id=OWNER_ID, roles=[]),
            command=SimpleNamespace(qualified_name="sec_probe"),
        )
        self.assertTrue(await main.bot.tree.interaction_check(ix5))

    # ── 8. Component callbacks cannot bypass the policy ────────────────────

    async def test_component_callbacks_cannot_bypass_the_gate(self):
        self.assertTrue(sg._ui_gates_installed, "main installs the UI gates")
        self.assertIn("gated", discord.ui.View.interaction_check.__qualname__)
        self.assertIn("gated", discord.ui.Modal.interaction_check.__qualname__)
        self.assertIn("gated", discord.ui.Item.interaction_check.__qualname__)

        class ProbeView(discord.ui.View):
            def __init__(self):
                super().__init__(timeout=None)
                self.ran = []

            @discord.ui.button(label="probe", custom_id="sec_probe_btn")
            async def probe(self, interaction, button):
                self.ran.append(interaction)

        class ProbeModal(discord.ui.Modal, title="probe"):
            pass

        user_install = FakeInteraction(
            guild_id=GUILD, owners={1: USER},
            client=FakeClient([make_guild(GUILD)]),
            itype=discord.InteractionType.component,
            data={"custom_id": "sec_probe_btn", "component_type": 2},
        )
        guild_install = authorized_ix(
            itype=discord.InteractionType.component,
            data={"custom_id": "sec_probe_btn", "component_type": 2},
        )

        # allowed: the component callback runs
        view_ok = ProbeView()
        await view_ok._scheduled_task(view_ok.children[0], guild_install)
        self.assertEqual(view_ok.ran, [guild_install])
        view_ok.stop()

        # rejected: the callback never runs, denial is sent, log records it
        view_bad = ProbeView()
        buf = io.StringIO()
        with ConnectSpy() as spy, redirect_stdout(buf):
            await view_bad._scheduled_task(view_bad.children[0], user_install)
        self.assertEqual(view_bad.ran, [], "component callback must not run")
        self.assertEqual(spy.calls, [], "rejected component must not touch the database")
        self.assertEqual(user_install.response.sent, [(sg.DENIAL_MESSAGE, True)])
        self.assertIn("reason=user_install", buf.getvalue())
        view_bad.stop()

        # item-level and view-level hooks are both gated
        self.assertFalse(await view_bad.children[0].interaction_check(user_install))
        self.assertFalse(await view_bad.interaction_check(user_install))

        # modals are gated too
        modal_bad = ProbeModal()
        with redirect_stdout(io.StringIO()):
            self.assertFalse(await modal_bad.interaction_check(user_install))

        # custom-id fallback listener: Shop purchase dispatch
        from cogs.shop import Shop
        shop = Shop.__new__(Shop)
        buy_ix = FakeInteraction(
            guild_id=GUILD, owners={1: USER},
            client=FakeClient([make_guild(GUILD)]),
            itype=discord.InteractionType.component,
            data={"custom_id": "shop_buy_5"},
        )
        with patch("cogs.shop.process_purchase", new_callable=AsyncMock) as purchase:
            with redirect_stdout(io.StringIO()):
                await Shop.on_interaction(shop, buy_ix)
            purchase.assert_not_awaited()
        self.assertEqual(buy_ix.response.sent, [(sg.DENIAL_MESSAGE, True)])

        # custom-id fallback listener: reaction-role select dispatch
        from cogs.reactionroles import ReactionRoles
        rr = ReactionRoles(MagicMock())
        # __init__ starts the expiry background loop; stop it so this test
        # process cannot leak an aiosqlite thread at shutdown.
        rr.expiry_check.cancel()
        rr_ix = FakeInteraction(
            guild_id=GUILD, owners={1: USER},
            client=FakeClient([make_guild(GUILD)]),
            itype=discord.InteractionType.component,
            data={"component_type": 3, "custom_id": "rr_sel_1_0", "values": ["5"]},
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            await rr.on_interaction(rr_ix)
        self.assertEqual(rr_ix.response.sent, [(sg.DENIAL_MESSAGE, True)])
        self.assertIn("reason=user_install", buf.getvalue())

    # ── 9. No database reads before authorization succeeds ─────────────────

    async def test_rejected_interactions_touch_no_database(self):
        scenarios = {
            "user install external": FakeInteraction(
                guild_id=EXTERNAL_GUILD, owners={1: USER}, client=FakeClient([])),
            "user install in guild": FakeInteraction(
                guild_id=GUILD, owners={1: USER},
                client=FakeClient([make_guild(GUILD)])),
            "dm": FakeInteraction(
                guild_id=None, owners={1: USER},
                client=FakeClient([make_guild(GUILD)])),
            "no membership": FakeInteraction(
                guild_id=GUILD, owners={0: GUILD}, client=FakeClient([])),
            "ambiguous": FakeInteraction(
                guild_id=GUILD, owners={}, client=FakeClient([make_guild(GUILD)])),
        }
        for label, ix in scenarios.items():
            with self.subTest(label):
                buf = io.StringIO()
                with ConnectSpy() as spy, redirect_stdout(buf):
                    allowed = await main.bot.tree.interaction_check(ix)
                    await main.bot.tree._call(ix)
                    self.assertFalse(await sg.enforce_interaction(ix))
                self.assertFalse(allowed, label)
                self.assertEqual(
                    spy.calls, [],
                    f"{label}: rejected before any database read or mutation")

    # ── 10. Allowlist / blocklist policy ───────────────────────────────────

    async def test_allowlist_and_blocklist_policy(self):
        # allowlist OFF (default): approved by membership alone
        ix = authorized_ix()
        with redirect_stdout(io.StringIO()):
            self.assertTrue(await main.bot.tree.interaction_check(ix))

        # enforce mode: unapproved guild rejected, approved guild allowed
        os.environ["ALLOWED_GUILD_IDS"] = str(GUILD)
        os.environ["GUILD_ALLOWLIST_MODE"] = "enforce"
        guild_allowlist.get_config.cache_clear()

        # an interaction from a different guild the bot is still a member of
        other_guild = make_guild(OTHER_GUILD)
        ix_other = FakeInteraction(
            guild_id=OTHER_GUILD, owners={0: OTHER_GUILD},
            client=FakeClient([other_guild]),
            command=SimpleNamespace(qualified_name="sec_probe"),
        )
        buf = io.StringIO()
        with ConnectSpy() as spy, redirect_stdout(buf):
            allowed = await main.bot.tree.interaction_check(ix_other)
        self.assertFalse(allowed)
        self.assertEqual(spy.calls, [])
        self.assertIn(f"reason={sg.REASON_NOT_ALLOWLISTED}", buf.getvalue())

        ix_approved = authorized_ix()
        with redirect_stdout(io.StringIO()):
            self.assertTrue(await main.bot.tree.interaction_check(ix_approved))

        # log mode keeps existing semantics: report, do not refuse
        os.environ["GUILD_ALLOWLIST_MODE"] = "log"
        guild_allowlist.get_config.cache_clear()
        with redirect_stdout(io.StringIO()):
            self.assertTrue(await main.bot.tree.interaction_check(ix_other))

        # blocklist: a blocked guild is rejected even while the bot is still
        # in it (the join/sweep lifecycle remains the removal mechanism)
        os.environ.pop("ALLOWED_GUILD_IDS", None)
        os.environ.pop("GUILD_ALLOWLIST_MODE", None)
        guild_allowlist.get_config.cache_clear()
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT OR REPLACE INTO blocked_guilds "
                "(guild_id, guild_name, reason, blocked_at, blocked_by) "
                "VALUES (?, ?, ?, ?, ?)",
                (GUILD, "blocked", "test", "2026-12-01T00:00:00+00:00", 1))
            await db.commit()
        try:
            ix = authorized_ix()
            buf = io.StringIO()
            with redirect_stdout(buf):
                allowed = await main.bot.tree.interaction_check(ix)
            self.assertFalse(allowed)
            self.assertIn(f"reason={sg.REASON_BLOCKLISTED}", buf.getvalue())
        finally:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "DELETE FROM blocked_guilds WHERE guild_id=?", (GUILD,))
                await db.commit()

        ix = authorized_ix()
        with redirect_stdout(io.StringIO()):
            self.assertTrue(await main.bot.tree.interaction_check(ix))

    # ── Audit log content ──────────────────────────────────────────────────

    async def test_audit_log_carries_required_fields_and_no_leak(self):
        ix = FakeInteraction(
            guild_id=EXTERNAL_GUILD, owners={1: USER},
            client=FakeClient([]),
            command=SimpleNamespace(qualified_name="balance"),
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            await sg.enforce_interaction(ix)
        log = buf.getvalue()
        self.assertIn(f"user={USER}", log)
        self.assertIn(f"guild={EXTERNAL_GUILD}", log)
        self.assertIn("command=balance", log)
        self.assertIn("context=user_install", log)
        self.assertIn("ts=", log)
        # the public response stays generic — no ids, no reasons
        content, ephemeral = ix.response.sent[0]
        self.assertEqual(content, sg.DENIAL_MESSAGE)
        self.assertTrue(ephemeral)
        self.assertNotIn(str(USER), content)
        self.assertNotIn(str(EXTERNAL_GUILD), content)


if __name__ == "__main__":
    unittest.main(verbosity=2)
