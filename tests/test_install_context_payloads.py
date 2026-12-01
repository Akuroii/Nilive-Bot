"""P0 registration-side regression: synced commands are Guild-Install only.

Run: python tests/test_install_context_payloads.py

Discord's Developer Portal install contexts are not enough: the *payload*
this bot actually syncs must carry

    contexts         = [0]   (GUILD only — no bot DM, no private channel)
    integration_types = [0]  (guild install only — no user install)

otherwise Discord keeps serving the command to user-installed copies of the
application even after the portal's User-Install toggle is off.  These tests
serialize the real command objects (the exact dicts ``CommandTree.sync``
would POST) and additionally scan the source for per-command overrides that
could widen the tree-level defaults set in ``main.NeroCommandTree.__init__``.

Discord is never contacted.  Post-deploy verification of the live payloads is
``scripts/verify_command_install_contexts.py`` (read-only GET).
"""
import asyncio
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_TMP = tempfile.mkdtemp(prefix="nilive-installctx-")
os.environ["OWNER_ID"] = "704453350384730237"
os.environ["DEV_ID"] = "555000111222333"
os.environ["SECRET_KEY"] = "installctx-test-secret-0123456789abcdef01234567"
os.environ["DATABASE_PATH"] = os.path.join(_TMP, "installctx.db")
os.environ["DISCORD_TOKEN"] = "test.token.value-with-no-credential"

import discord  # noqa: E402
from discord import app_commands  # noqa: E402

import main  # noqa: E402  — real NeroCommandTree with the pinned defaults
from database import init_db  # noqa: E402

REPO = Path(__file__).resolve().parents[1]

GUILD_ONLY_CONTEXTS = [0]            # discord InteractionContextType.GUILD
GUILD_INSTALL_TYPES = [0]            # discord InstallationType.GUILD_INSTALL

# Tokens that would re-enable User Install or non-guild contexts on a
# per-command basis.  main.py legitimately passes allowed_contexts=/
# allowed_installs= to CommandTree.__init__ (the tree-level default under
# test), so the scan targets cogs — where a command-level override would
# silently widen the payload for that one command.
_OVERRIDE_TOKENS = (
    "allowed_contexts",
    "allowed_installs",
    "__discord_app_commands_contexts__",
    "__discord_app_commands_installs__",
)


def _serialize(command):
    """The exact dict CommandTree.sync() would send for this command."""
    return command.to_dict(main.bot.tree)


def _cancel_all_task_loops():
    """Stop every discord.ext.tasks loop the loaded cogs started.

    Without this, a background loop (e.g. reaction-role expiry) can hold an
    aiosqlite thread open when the test process exits, hanging interpreter
    shutdown.  Same hygiene scripts/test_studio_acceptance.py applies.
    """
    from discord.ext import tasks
    for cog in list(getattr(main.bot, "cogs", {}).values()):
        for name in dir(cog):
            if name.startswith("_"):
                continue
            obj = getattr(cog, name, None)
            if isinstance(obj, tasks.Loop):
                obj.cancel()


class InstallContextPayloadTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(init_db())

    async def asyncSetUp(self):
        # Fresh probe commands per test; never leave residue for other files.
        for name in ("ctx_probe_slash", "ctx_probe_menu", "ctx_probe_group"):
            try:
                main.bot.tree.remove_command(name)
            except Exception:
                pass

    async def asyncTearDown(self):
        for name in ("ctx_probe_slash", "ctx_probe_menu", "ctx_probe_group"):
            try:
                main.bot.tree.remove_command(name)
            except Exception:
                pass
        _cancel_all_task_loops()

    # ── tree-level defaults ────────────────────────────────────────────────

    def test_tree_defaults_are_guild_install_and_guild_context_only(self):
        tree = main.bot.tree
        self.assertEqual(tree.allowed_contexts.to_array(), GUILD_ONLY_CONTEXTS)
        self.assertEqual(tree.allowed_installs.to_array(), GUILD_INSTALL_TYPES)
        self.assertTrue(tree.allowed_contexts.guild)
        self.assertFalse(tree.allowed_contexts.dm_channel)
        self.assertFalse(tree.allowed_contexts.private_channel)
        self.assertTrue(tree.allowed_installs.guild)
        self.assertFalse(tree.allowed_installs.user)

    # ── per-shape payload serialization ────────────────────────────────────

    async def test_slash_command_payload_is_guild_only(self):
        @main.bot.tree.command(name="ctx_probe_slash", description="payload probe")
        async def probe(interaction):
            pass

        payload = _serialize(probe)
        self.assertEqual(payload["contexts"], GUILD_ONLY_CONTEXTS)
        self.assertEqual(payload["integration_types"], GUILD_INSTALL_TYPES)

    async def test_context_menu_payload_is_guild_only(self):
        @main.bot.tree.context_menu(name="ctx_probe_menu")
        async def probe(interaction: discord.Interaction, user: discord.User):
            pass

        payload = _serialize(probe)
        self.assertEqual(payload["contexts"], GUILD_ONLY_CONTEXTS)
        self.assertEqual(payload["integration_types"], GUILD_INSTALL_TYPES)

    async def test_group_and_subcommand_payload_is_guild_only(self):
        group = app_commands.Group(name="ctx_probe_group", description="probe")

        @group.command(name="sub", description="sub")
        async def sub(interaction):
            pass

        main.bot.tree.add_command(group)
        payload = _serialize(group)
        self.assertEqual(payload["contexts"], GUILD_ONLY_CONTEXTS)
        self.assertEqual(payload["integration_types"], GUILD_INSTALL_TYPES)

    async def test_guild_only_command_does_not_widen_contexts(self):
        @main.bot.tree.command(name="ctx_probe_slash", description="payload probe")
        @app_commands.guild_only()
        async def probe(interaction):
            pass

        payload = _serialize(probe)
        self.assertEqual(payload["contexts"], GUILD_ONLY_CONTEXTS)
        self.assertEqual(payload["integration_types"], GUILD_INSTALL_TYPES)
        self.assertFalse(payload["dm_permission"])

    # ── every command this bot really registers ────────────────────────────

    async def test_all_registered_commands_serialize_guild_only(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            await main.load_cogs()
        self.assertEqual(
            main.bot.failed_cogs, [],
            f"cogs failed to load: {main.bot.failed_cogs}")

        commands = main.bot.tree._get_all_commands()
        # Sanity: this must be the real command surface, not an empty tree.
        self.assertGreaterEqual(len(commands), 30, "expected the full command set")

        offenders = []
        for command in commands:
            payload = command.to_dict(main.bot.tree)
            if payload.get("contexts") != GUILD_ONLY_CONTEXTS:
                offenders.append((command.name, "contexts", payload.get("contexts")))
            if payload.get("integration_types") != GUILD_INSTALL_TYPES:
                offenders.append(
                    (command.name, "integration_types", payload.get("integration_types")))
        self.assertEqual(
            offenders, [],
            "commands synced with non-guild contexts/install types: "
            f"{offenders}")

    # ── source scan: no per-command override can widen the defaults ───────

    def test_no_source_override_reenables_user_install_or_private_contexts(self):
        offenders = []
        for path in sorted((REPO / "cogs").rglob("*.py")):
            text = path.read_text(encoding="utf-8", errors="replace")
            for token in _OVERRIDE_TOKENS:
                if token in text:
                    offenders.append(f"{path.relative_to(REPO)}: {token}")
        self.assertEqual(
            offenders, [],
            "command-level context/install overrides are forbidden — they "
            f"would re-enable User Install or private contexts: {offenders}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
