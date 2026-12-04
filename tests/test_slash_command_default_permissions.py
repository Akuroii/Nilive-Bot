"""Regression tests: centralized Slash Command default_permissions policy on NeroCommandTree.

Run:
    python tests/test_slash_command_default_permissions.py
    python -m pytest -q tests/test_slash_command_default_permissions.py

Loads all 35 live extensions through main.load_cogs() against a throwaway SQLite
database in a temporary directory (no network calls, no production data touched).
"""
from __future__ import annotations

import ast
import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import discord
from discord import app_commands

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

EXPECTED_PUBLIC_SLASH_COMMANDS = frozenset({
    "streak",
    "rank",
    "level",
    "leaderboard",
    "give",
    "inventory",
    "wallet",
    "missions",
    "richest",
})

EXPECTED_SLASH_COUNT = 96
EXPECTED_RESTRICTED_SLASH_COUNT = 87
EXPECTED_CONTEXT_MENU_COUNT = 1
EXPECTED_TOTAL_APP_COMMANDS = 97
EXPECTED_COG_COUNT = 35


class _ScratchEnv:
    """Isolated runtime environment for importing main.py and loading live cogs."""

    scratch_dir: str | None = None
    main_mod = None
    loop: asyncio.AbstractEventLoop | None = None

    @classmethod
    def boot(cls):
        if cls.main_mod is not None:
            return cls.main_mod, cls.loop

        cls.scratch_dir = tempfile.mkdtemp(prefix="nilive-slash-perms-")
        os.environ.setdefault("DATABASE_PATH", os.path.join(cls.scratch_dir, "scratch.db"))
        os.environ.setdefault("OWNER_ID", "704453350384730237")
        os.environ.setdefault("DEV_ID", "704453350384730238")
        os.environ.setdefault(
            "DISCORD_TOKEN",
            "M" * 24 + "." + "A" * 6 + "." + "B" * 30,
        )

        import main as bot_main
        from database import init_db

        cls.loop = asyncio.new_event_loop()
        cls.loop.run_until_complete(init_db())
        if not getattr(bot_main.bot, "loaded_cogs", None):
            cls.loop.run_until_complete(bot_main.load_cogs())

        cls.main_mod = bot_main
        return cls.main_mod, cls.loop

    @classmethod
    def cleanup(cls):
        if cls.main_mod is not None and cls.loop is not None:
            try:
                if not cls.main_mod.bot.is_closed():
                    cls.loop.run_until_complete(cls.main_mod.bot.close())
            except Exception:
                pass
            try:
                cls.loop.close()
            except Exception:
                pass
            cls.loop = None
        if cls.scratch_dir and os.path.isdir(cls.scratch_dir):
            shutil.rmtree(cls.scratch_dir, ignore_errors=True)
            cls.scratch_dir = None


def _class_command_def(cmd: app_commands.Command) -> app_commands.Command:
    """Locate the original class-level Command descriptor on cmd's Cog class."""
    cog_cls = type(cmd.binding)
    for attr in vars(cog_cls).values():
        if isinstance(attr, app_commands.Command) and attr.name == cmd.name:
            return attr
    raise AssertionError(f"Could not locate class-level Command for /{cmd.name} on {cog_cls}")


class LiveRegistrationPermissionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main, cls.loop = _ScratchEnv.boot()
        cls.bot = cls.main.bot
        cls.tree = cls.bot.tree

    def _partition_commands(self):
        all_cmds = self.tree.get_commands()
        slash = [c for c in all_cmds if isinstance(c, app_commands.Command)]
        groups = [c for c in all_cmds if isinstance(c, app_commands.Group)]
        ctx_menus = [c for c in all_cmds if isinstance(c, app_commands.ContextMenu)]
        return all_cmds, slash, groups, ctx_menus

    # ── A. Registration integrity ────────────────────────────────────────

    def test_all_live_extensions_load_without_failure(self):
        self.assertEqual(len(self.bot.loaded_cogs), EXPECTED_COG_COUNT)
        self.assertEqual(self.bot.failed_cogs, [])

    def test_command_counts_and_no_duplicates(self):
        all_cmds, slash, groups, ctx_menus = self._partition_commands()

        self.assertEqual(len(slash), EXPECTED_SLASH_COUNT)
        self.assertEqual(len(ctx_menus), EXPECTED_CONTEXT_MENU_COUNT)
        self.assertEqual(len(groups), 0)
        self.assertEqual(len(all_cmds), EXPECTED_TOTAL_APP_COMMANDS)
        self.assertEqual(getattr(self.tree, "_guild_commands", {}), {})

        slash_names = [c.name for c in slash]
        self.assertEqual(len(slash_names), len(set(slash_names)), "Duplicate slash commands registered")

    # ── B. Public allowlist ──────────────────────────────────────────────

    def test_public_allowlist_constant_matches_approved_nine(self):
        self.assertEqual(
            self.main.NeroCommandTree.PUBLIC_SLASH_COMMANDS,
            EXPECTED_PUBLIC_SLASH_COMMANDS,
        )

    def test_public_commands_unrestricted_and_unchanged(self):
        _, slash, _, _ = self._partition_commands()
        by_name = {c.name: c for c in slash}

        self.assertNotIn(
            "mission",
            by_name,
            "'mission' (singular) must not exist; actual registered name is 'missions'",
        )

        for name in EXPECTED_PUBLIC_SLASH_COMMANDS:
            self.assertIn(name, by_name, f"Allowlisted command /{name} missing from tree")
            cmd = by_name[name]
            payload = cmd.to_dict(self.tree)

            self.assertIsNone(
                cmd.default_permissions,
                f"Public command /{name} must have default_permissions=None",
            )
            self.assertIsNone(
                payload["default_member_permissions"],
                f"Public command /{name} must serialize default_member_permissions=None",
            )

            cls_def = _class_command_def(cmd)
            self.assertIs(cmd.callback, cls_def.callback, f"Public command /{name} callback was altered")
            self.assertEqual(cmd.checks, cls_def.checks, f"Public command /{name} checks were altered")

    # ── C. Restricted commands ───────────────────────────────────────────

    def test_all_other_slash_commands_restricted_to_admin_default(self):
        _, slash, _, _ = self._partition_commands()
        restricted = [c for c in slash if c.name not in EXPECTED_PUBLIC_SLASH_COMMANDS]

        self.assertEqual(len(restricted), EXPECTED_RESTRICTED_SLASH_COUNT)

        for cmd in restricted:
            payload = cmd.to_dict(self.tree)
            self.assertEqual(
                cmd.default_permissions,
                discord.Permissions(),
                f"Restricted command /{cmd.name} must have default_permissions=discord.Permissions()",
            )
            self.assertEqual(
                cmd.default_permissions.value,
                0,
                f"Restricted command /{cmd.name} default_permissions.value must be 0",
            )
            self.assertEqual(
                payload["default_member_permissions"],
                0,
                f"Restricted command /{cmd.name} must serialize default_member_permissions=0",
            )

            cls_def = _class_command_def(cmd)
            self.assertIs(cmd.callback, cls_def.callback, f"Restricted command /{cmd.name} callback was altered")
            self.assertEqual(cmd.checks, cls_def.checks, f"Restricted command /{cmd.name} checks were altered")

    def test_dev_leave_guild_remains_admin_restricted(self):
        cmd = self.tree.get_command("dev_leave_guild")
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd.default_permissions, discord.Permissions())
        self.assertEqual(cmd.to_dict(self.tree)["default_member_permissions"], 0)

    # ── D. Context Menu ──────────────────────────────────────────────────

    def test_report_message_context_menu_unchanged(self):
        _, _, _, ctx_menus = self._partition_commands()
        self.assertEqual(len(ctx_menus), 1)
        ctx_menu = ctx_menus[0]

        self.assertEqual(ctx_menu.name, "Report Message")
        self.assertEqual(ctx_menu.type, discord.AppCommandType.message)
        self.assertIsNone(ctx_menu.default_permissions)
        self.assertIsNone(ctx_menu.to_dict(self.tree)["default_member_permissions"])

        report_cog = self.bot.get_cog("Report")
        self.assertIsNotNone(report_cog)
        self.assertIs(ctx_menu.callback.__func__, type(report_cog).report_message_ctx)

    # ── E. Registration lifecycle (reload) ───────────────────────────────

    def test_extension_reload_reapplies_policy_consistently(self):
        for ext in ("cogs.leveling", "cogs.missions", "cogs.guild_admin", "cogs.report"):
            self.loop.run_until_complete(self.bot.reload_extension(ext))

        all_cmds, slash, groups, ctx_menus = self._partition_commands()
        self.assertEqual(len(slash), EXPECTED_SLASH_COUNT)
        self.assertEqual(len(ctx_menus), EXPECTED_CONTEXT_MENU_COUNT)
        self.assertEqual(len(groups), 0)
        self.assertEqual(len(all_cmds), EXPECTED_TOTAL_APP_COMMANDS)

        for pub in ("rank", "level", "leaderboard", "missions"):
            cmd = self.tree.get_command(pub)
            self.assertIsNotNone(cmd)
            self.assertIsNone(cmd.default_permissions)
            self.assertIsNone(cmd.to_dict(self.tree)["default_member_permissions"])

        for restr in ("setxp", "prestige", "mission_create", "dev_leave_guild", "report_setup"):
            cmd = self.tree.get_command(restr)
            self.assertIsNotNone(cmd)
            self.assertEqual(cmd.default_permissions, discord.Permissions())
            self.assertEqual(cmd.to_dict(self.tree)["default_member_permissions"], 0)

        self.assertEqual(ctx_menus[0].name, "Report Message")
        self.assertIsNone(ctx_menus[0].default_permissions)
        self.assertIsNone(ctx_menus[0].to_dict(self.tree)["default_member_permissions"])


class IsolatedNeroCommandTreePolicyTests(unittest.TestCase):
    """Tests NeroCommandTree in isolation (mirroring scripts/test_guild_install_only.py)."""

    def _make_ast_isolated_tree(self):
        path = REPO_ROOT / "main.py"
        source = path.read_text(encoding="utf-8")
        tree_ast = ast.parse(source)
        node = next(
            n for n in tree_ast.body
            if isinstance(n, ast.ClassDef) and n.name == "NeroCommandTree"
        )
        module = ast.Module(body=[node], type_ignores=[])
        namespace = {"discord": discord}
        exec(compile(module, str(path), "exec"), namespace)
        tree_cls = namespace["NeroCommandTree"]
        client = SimpleNamespace(
            http=object(),
            _connection=SimpleNamespace(_command_tree=None),
        )
        return tree_cls(client)

    def test_ast_isolated_tree_executes_with_only_discord_namespace(self):
        tree = self._make_ast_isolated_tree()

        async def _noop(interaction):
            pass

        pub_cmd = app_commands.Command(name="rank", description="pub", callback=_noop)
        new_cmd = app_commands.Command(name="future_admin_cmd", description="new", callback=_noop)
        tree.add_command(pub_cmd)
        tree.add_command(new_cmd)

        self.assertIsNone(pub_cmd.default_permissions)
        self.assertIsNone(pub_cmd.to_dict(tree)["default_member_permissions"])
        self.assertEqual(new_cmd.default_permissions, discord.Permissions())
        self.assertEqual(new_cmd.to_dict(tree)["default_member_permissions"], 0)

    def test_future_command_groups_always_fail_closed(self):
        tree = self._make_ast_isolated_tree()

        async def _noop(interaction):
            pass

        # 1. Ordinary new group
        grp = app_commands.Group(name="future_group", description="grp")
        grp.add_command(app_commands.Command(name="sub", description="sub", callback=_noop))
        tree.add_command(grp)
        self.assertEqual(grp.default_permissions, discord.Permissions())
        self.assertEqual(grp.to_dict(tree)["default_member_permissions"], 0)

        # 2. Even a group whose name collides with a public command name must fail closed
        colliding_grp = app_commands.Group(name="rank", description="colliding group")
        sub_cmd = app_commands.Command(name="child", description="child", callback=_noop)
        colliding_grp.add_command(sub_cmd)
        tree.add_command(sub_cmd)
        self.assertEqual(colliding_grp.default_permissions, discord.Permissions())
        self.assertEqual(colliding_grp.to_dict(tree)["default_member_permissions"], 0)

    def test_context_menu_not_modified_by_slash_policy(self):
        tree = self._make_ast_isolated_tree()

        async def _ctx_cb(interaction: discord.Interaction, message: discord.Message):
            pass

        ctx_public = app_commands.ContextMenu(name="Some Message Action", callback=_ctx_cb)
        tree.add_command(ctx_public)
        self.assertIsNone(ctx_public.default_permissions)
        self.assertIsNone(ctx_public.to_dict(tree)["default_member_permissions"])

    def test_parent_exception_and_override_behavior_preserved(self):
        tree = self._make_ast_isolated_tree()

        with self.assertRaises(TypeError):
            tree.add_command("not_a_command")  # type: ignore[arg-type]

        async def _noop(interaction):
            pass

        cmd1 = app_commands.Command(name="dup_cmd", description="one", callback=_noop)
        cmd2 = app_commands.Command(name="dup_cmd", description="two", callback=_noop)
        tree.add_command(cmd1)
        with self.assertRaises(app_commands.CommandAlreadyRegistered):
            tree.add_command(cmd2)

        tree.add_command(cmd2, override=True)
        self.assertIs(tree.get_command("dup_cmd"), cmd2)
        self.assertEqual(cmd2.to_dict(tree)["default_member_permissions"], 0)


def tearDownModule():
    _ScratchEnv.cleanup()


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        _ScratchEnv.cleanup()
