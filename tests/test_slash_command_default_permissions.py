"""Regression tests: centralized Slash Command default_permissions policy on NeroCommandTree.

Run:
    python tests/test_slash_command_default_permissions.py
    python -m pytest -q tests/test_slash_command_default_permissions.py

Live `main`/`database`/`cogs.*` checks execute inside a fresh Python subprocess
with an explicitly isolated environment pointing exclusively at a throwaway
SQLite database in a temporary directory. That guarantees:
- inherited DATABASE_PATH / NERO_ENVIRONMENT / STAGING_DATABASE_PATH values
  cannot redirect database access to production or staging files;
- the parent test process's os.environ and sys.modules are never polluted;
- database.DB_PATH and utils.db_config.DB_PATH are verified against the scratch
  path BEFORE database.init_db() is ever called.
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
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
    "convert",
    "trade",
})

# 97 slash commands + 1 context menu. /boost_warnchannel was registered in
# cogs/boost.py but never added to the classification matrix or the dashboard
# catalog, so it was invisible to the dashboard and refused by the access API.
# tests/test_command_inventory_sources_agree.py is the real guard (set-based);
# these totals are kept as a coarse tripwire only.
EXPECTED_SLASH_COUNT = 97
EXPECTED_RESTRICTED_SLASH_COUNT = 86
EXPECTED_CONTEXT_MENU_COUNT = 1
EXPECTED_TOTAL_APP_COMMANDS = 98
EXPECTED_COG_COUNT = 35

_RESULT_MARKER = "__SLASH_PERMS_PROBE_JSON__:"

_TEST_OWNER_ID = "704453350384730237"
_TEST_DEV_ID = "704453350384730238"
_TEST_DISCORD_TOKEN = "M" * 24 + "." + "A" * 6 + "." + "B" * 30


def _build_isolated_subprocess_env(
    scratch_dir: str,
    base_env: dict[str, str] | None = None,
) -> tuple[dict[str, str], str, str]:
    """Return (isolated_env, scratch_db_path, unused_staging_path).

    Explicitly forces deterministic test-only values so neither inherited
    process env vars nor a local .env loaded by main.py's load_dotenv() can
    redirect database access outside `scratch_dir`.
    """
    env = dict(os.environ if base_env is None else base_env)
    scratch_db = os.path.abspath(os.path.join(scratch_dir, "scratch.db"))
    unused_staging_db = os.path.abspath(os.path.join(scratch_dir, "unused_staging.db"))

    env["NERO_ENVIRONMENT"] = "production"
    env["DATABASE_PATH"] = scratch_db
    # Explicitly set to a distinct scratch path rather than merely unsetting so
    # main.py's load_dotenv() cannot populate a real STAGING_DATABASE_PATH or
    # SECONDARY_BACKUP_DIR from a local .env file.
    env["STAGING_DATABASE_PATH"] = unused_staging_db
    env["SECONDARY_BACKUP_DIR"] = ""
    env["OWNER_ID"] = _TEST_OWNER_ID
    env["DEV_ID"] = _TEST_DEV_ID
    env["DISCORD_TOKEN"] = _TEST_DISCORD_TOKEN
    return env, scratch_db, unused_staging_db


def _assert_scratch_db_binding(
    *,
    expected_scratch_db: str,
    scratch_dir: str,
    db_config_mod,
    database_mod,
    main_mod=None,
) -> None:
    """Fail safely before init_db() if resolved DB paths deviate from scratch."""
    expected_abs = os.path.abspath(expected_scratch_db)
    scratch_root = os.path.abspath(scratch_dir) + os.sep

    if not expected_abs.startswith(scratch_root):
        raise RuntimeError(
            f"Expected DB path {expected_abs!r} is not inside scratch dir {scratch_root!r}"
        )

    for label, mod in (
        ("utils.db_config", db_config_mod),
        ("database", database_mod),
    ):
        actual_env = getattr(mod, "NERO_ENVIRONMENT", None)
        if actual_env != "production":
            raise RuntimeError(
                f"{label}.NERO_ENVIRONMENT={actual_env!r}; expected 'production'"
            )
        actual_path = os.path.abspath(getattr(mod, "DB_PATH", ""))
        if actual_path != expected_abs:
            raise RuntimeError(
                f"{label}.DB_PATH={actual_path!r} does not match expected scratch DB {expected_abs!r}"
            )

    if main_mod is not None:
        main_path = os.path.abspath(getattr(main_mod, "DB_PATH", ""))
        if main_path != expected_abs:
            raise RuntimeError(
                f"main.DB_PATH={main_path!r} does not match expected scratch DB {expected_abs!r}"
            )


_LIVE_PROBE_SCRIPT = textwrap.dedent(
    """
    import asyncio
    import json
    import os
    import sys

    sys.path.insert(0, os.environ["_PROBE_REPO_ROOT"])
    from tests.test_slash_command_default_permissions import _assert_scratch_db_binding

    expected_db = os.path.abspath(os.environ["_PROBE_EXPECTED_DB"])
    scratch_dir = os.path.abspath(os.environ["_PROBE_SCRATCH_DIR"])
    unused_staging = os.path.abspath(os.environ["_PROBE_UNUSED_STAGING_DB"])
    marker = os.environ["_PROBE_MARKER"]
    run_full = os.environ.get("_PROBE_FULL", "1") == "1"

    import utils.db_config as db_config
    import database
    _assert_scratch_db_binding(
        expected_scratch_db=expected_db,
        scratch_dir=scratch_dir,
        db_config_mod=db_config,
        database_mod=database,
    )

    import main as bot_main
    _assert_scratch_db_binding(
        expected_scratch_db=expected_db,
        scratch_dir=scratch_dir,
        db_config_mod=db_config,
        database_mod=database,
        main_mod=bot_main,
    )

    import discord
    from discord import app_commands

    def _class_command_def(cmd):
        cog_cls = type(cmd.binding)
        for attr in vars(cog_cls).values():
            if isinstance(attr, app_commands.Command) and attr.name == cmd.name:
                return attr
        raise AssertionError(f"Could not locate class-level Command for /{cmd.name} on {cog_cls}")

    def _snapshot(bot):
        tree = bot.tree
        all_cmds = tree.get_commands()
        slash = [c for c in all_cmds if isinstance(c, app_commands.Command)]
        groups = [c for c in all_cmds if isinstance(c, app_commands.Group)]
        ctx_menus = [c for c in all_cmds if isinstance(c, app_commands.ContextMenu)]

        slash_records = []
        for cmd in slash:
            payload = cmd.to_dict(tree)
            cls_def = _class_command_def(cmd)
            slash_records.append({
                "name": cmd.name,
                "default_permissions_is_none": cmd.default_permissions is None,
                "default_permissions_value": (
                    None if cmd.default_permissions is None else cmd.default_permissions.value
                ),
                "payload_default_member_permissions": payload["default_member_permissions"],
                "callback_preserved": cmd.callback is cls_def.callback,
                "checks_preserved": cmd.checks == cls_def.checks,
            })

        report_cog = bot.get_cog("Report")
        ctx_records = []
        for ctx_menu in ctx_menus:
            payload = ctx_menu.to_dict(tree)
            cb_preserved = (
                report_cog is not None
                and ctx_menu.callback.__func__ is type(report_cog).report_message_ctx
            )
            ctx_records.append({
                "name": ctx_menu.name,
                "type_value": ctx_menu.type.value,
                "default_permissions_is_none": ctx_menu.default_permissions is None,
                "default_permissions_value": (
                    None if ctx_menu.default_permissions is None else ctx_menu.default_permissions.value
                ),
                "payload_default_member_permissions": payload["default_member_permissions"],
                "callback_preserved": cb_preserved,
            })

        return {
            "total_app_commands": len(all_cmds),
            "slash_count": len(slash),
            "group_count": len(groups),
            "context_menu_count": len(ctx_menus),
            "guild_commands_empty": getattr(tree, "_guild_commands", {}) == {},
            "slash": slash_records,
            "context_menus": ctx_records,
        }

    async def _run():
        # Re-verify resolved DB paths immediately prior to init_db().
        _assert_scratch_db_binding(
            expected_scratch_db=expected_db,
            scratch_dir=scratch_dir,
            db_config_mod=db_config,
            database_mod=database,
            main_mod=bot_main,
        )
        await database.init_db()

        result = {
            "expected_db_path": expected_db,
            "resolved_db_config_path": os.path.abspath(db_config.DB_PATH),
            "resolved_database_path": os.path.abspath(database.DB_PATH),
            "resolved_main_db_path": os.path.abspath(bot_main.DB_PATH),
            "nero_environment": database.NERO_ENVIRONMENT,
            "scratch_db_exists": os.path.exists(expected_db),
            "unused_staging_exists": os.path.exists(unused_staging),
        }

        if run_full:
            await bot_main.load_cogs()
            result["loaded_cogs"] = list(bot_main.bot.loaded_cogs)
            result["failed_cogs"] = list(bot_main.bot.failed_cogs)
            result["public_allowlist"] = sorted(bot_main.NeroCommandTree.PUBLIC_SLASH_COMMANDS)
            result["initial"] = _snapshot(bot_main.bot)

            for ext in ("cogs.leveling", "cogs.missions", "cogs.guild_admin", "cogs.report"):
                await bot_main.bot.reload_extension(ext)
            result["after_reload"] = _snapshot(bot_main.bot)

        await bot_main.bot.close()
        return result

    report = asyncio.run(_run())
    print(marker + json.dumps(report))
    """
)


def _run_isolated_probe(*, full: bool = True, base_env: dict[str, str] | None = None) -> dict:
    """Execute the live boot/reload probe in a clean subprocess with scratch DB."""
    scratch_dir = tempfile.mkdtemp(prefix="nilive-slash-perms-")
    try:
        env, scratch_db, unused_staging_db = _build_isolated_subprocess_env(
            scratch_dir, base_env=base_env
        )
        env["_PROBE_REPO_ROOT"] = str(REPO_ROOT)
        env["_PROBE_EXPECTED_DB"] = scratch_db
        env["_PROBE_SCRATCH_DIR"] = scratch_dir
        env["_PROBE_UNUSED_STAGING_DB"] = unused_staging_db
        env["_PROBE_MARKER"] = _RESULT_MARKER
        env["_PROBE_FULL"] = "1" if full else "0"

        proc = subprocess.run(
            [sys.executable, "-c", _LIVE_PROBE_SCRIPT],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"Isolated probe failed (exit {proc.returncode}):\n"
                f"--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}"
            )

        for line in reversed(proc.stdout.splitlines()):
            if line.startswith(_RESULT_MARKER):
                return json.loads(line[len(_RESULT_MARKER):])

        raise AssertionError(
            f"Isolated probe did not emit {_RESULT_MARKER}:\n"
            f"--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}"
        )
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)


class LiveRegistrationPermissionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = _run_isolated_probe(full=True)

    # ── Database isolation verification ──────────────────────────────────

    def test_live_probe_used_only_temporary_scratch_database(self):
        r = self.report
        self.assertEqual(r["nero_environment"], "production")
        self.assertEqual(r["resolved_db_config_path"], r["expected_db_path"])
        self.assertEqual(r["resolved_database_path"], r["expected_db_path"])
        self.assertEqual(r["resolved_main_db_path"], r["expected_db_path"])
        self.assertTrue(r["scratch_db_exists"])
        self.assertFalse(r["unused_staging_exists"])
        self.assertIn("nilive-slash-perms-", r["resolved_database_path"])

    # ── A. Registration integrity ────────────────────────────────────────

    def test_all_live_extensions_load_without_failure(self):
        self.assertEqual(len(self.report["loaded_cogs"]), EXPECTED_COG_COUNT)
        self.assertEqual(self.report["failed_cogs"], [])

    def test_command_counts_and_no_duplicates(self):
        snap = self.report["initial"]
        self.assertEqual(snap["slash_count"], EXPECTED_SLASH_COUNT)
        self.assertEqual(snap["context_menu_count"], EXPECTED_CONTEXT_MENU_COUNT)
        self.assertEqual(snap["group_count"], 0)
        self.assertEqual(snap["total_app_commands"], EXPECTED_TOTAL_APP_COMMANDS)
        self.assertTrue(snap["guild_commands_empty"])

        slash_names = [c["name"] for c in snap["slash"]]
        self.assertEqual(len(slash_names), len(set(slash_names)), "Duplicate slash commands registered")

    # ── B. Public allowlist ──────────────────────────────────────────────

    def test_public_allowlist_constant_matches_approved_nine(self):
        self.assertEqual(
            frozenset(self.report["public_allowlist"]),
            EXPECTED_PUBLIC_SLASH_COMMANDS,
        )

    def test_public_commands_unrestricted_and_unchanged(self):
        by_name = {c["name"]: c for c in self.report["initial"]["slash"]}

        self.assertNotIn(
            "mission",
            by_name,
            "'mission' (singular) must not exist; actual registered name is 'missions'",
        )

        for name in EXPECTED_PUBLIC_SLASH_COMMANDS:
            self.assertIn(name, by_name, f"Allowlisted command /{name} missing from tree")
            rec = by_name[name]
            self.assertTrue(
                rec["default_permissions_is_none"],
                f"Public command /{name} must have default_permissions=None",
            )
            self.assertIsNone(
                rec["payload_default_member_permissions"],
                f"Public command /{name} must serialize default_member_permissions=None",
            )
            self.assertTrue(rec["callback_preserved"], f"Public command /{name} callback was altered")
            self.assertTrue(rec["checks_preserved"], f"Public command /{name} checks were altered")

    # ── C. Restricted commands ───────────────────────────────────────────

    def test_all_other_slash_commands_restricted_to_admin_default(self):
        restricted = [
            c for c in self.report["initial"]["slash"]
            if c["name"] not in EXPECTED_PUBLIC_SLASH_COMMANDS
        ]
        self.assertEqual(len(restricted), EXPECTED_RESTRICTED_SLASH_COUNT)

        for rec in restricted:
            name = rec["name"]
            self.assertFalse(
                rec["default_permissions_is_none"],
                f"Restricted command /{name} must not have default_permissions=None",
            )
            self.assertEqual(
                rec["default_permissions_value"],
                0,
                f"Restricted command /{name} default_permissions.value must be 0",
            )
            self.assertEqual(
                rec["payload_default_member_permissions"],
                0,
                f"Restricted command /{name} must serialize default_member_permissions=0",
            )
            self.assertTrue(rec["callback_preserved"], f"Restricted command /{name} callback was altered")
            self.assertTrue(rec["checks_preserved"], f"Restricted command /{name} checks were altered")

    def test_dev_leave_guild_remains_admin_restricted(self):
        by_name = {c["name"]: c for c in self.report["initial"]["slash"]}
        self.assertIn("dev_leave_guild", by_name)
        rec = by_name["dev_leave_guild"]
        self.assertEqual(rec["default_permissions_value"], 0)
        self.assertEqual(rec["payload_default_member_permissions"], 0)
        self.assertTrue(rec["callback_preserved"])
        self.assertTrue(rec["checks_preserved"])

    # ── D. Context Menu ──────────────────────────────────────────────────

    def test_report_message_context_menu_unchanged(self):
        ctx_menus = self.report["initial"]["context_menus"]
        self.assertEqual(len(ctx_menus), 1)
        ctx_menu = ctx_menus[0]

        self.assertEqual(ctx_menu["name"], "Report Message")
        self.assertEqual(ctx_menu["type_value"], discord.AppCommandType.message.value)
        self.assertTrue(ctx_menu["default_permissions_is_none"])
        self.assertIsNone(ctx_menu["payload_default_member_permissions"])
        self.assertTrue(ctx_menu["callback_preserved"])

    # ── E. Registration lifecycle (reload) ───────────────────────────────

    def test_extension_reload_reapplies_policy_consistently(self):
        snap = self.report["after_reload"]
        self.assertEqual(snap["slash_count"], EXPECTED_SLASH_COUNT)
        self.assertEqual(snap["context_menu_count"], EXPECTED_CONTEXT_MENU_COUNT)
        self.assertEqual(snap["group_count"], 0)
        self.assertEqual(snap["total_app_commands"], EXPECTED_TOTAL_APP_COMMANDS)

        by_name = {c["name"]: c for c in snap["slash"]}
        for pub in ("rank", "level", "leaderboard", "missions"):
            self.assertIn(pub, by_name)
            self.assertTrue(by_name[pub]["default_permissions_is_none"])
            self.assertIsNone(by_name[pub]["payload_default_member_permissions"])
            self.assertTrue(by_name[pub]["callback_preserved"])
            self.assertTrue(by_name[pub]["checks_preserved"])

        for restr in ("setxp", "prestige", "mission_create", "dev_leave_guild", "report_setup"):
            self.assertIn(restr, by_name)
            self.assertEqual(by_name[restr]["default_permissions_value"], 0)
            self.assertEqual(by_name[restr]["payload_default_member_permissions"], 0)
            self.assertTrue(by_name[restr]["callback_preserved"])
            self.assertTrue(by_name[restr]["checks_preserved"])

        ctx_menus = snap["context_menus"]
        self.assertEqual(len(ctx_menus), 1)
        self.assertEqual(ctx_menus[0]["name"], "Report Message")
        self.assertTrue(ctx_menus[0]["default_permissions_is_none"])
        self.assertIsNone(ctx_menus[0]["payload_default_member_permissions"])
        self.assertTrue(ctx_menus[0]["callback_preserved"])


class DatabaseIsolationTests(unittest.TestCase):
    """Explicitly verifies inherited environment variables cannot redirect DB access."""

    def _snapshot_env(self) -> dict[str, str | None]:
        keys = (
            "DATABASE_PATH",
            "NERO_ENVIRONMENT",
            "STAGING_DATABASE_PATH",
            "SECONDARY_BACKUP_DIR",
            "OWNER_ID",
            "DEV_ID",
            "DISCORD_TOKEN",
        )
        return {k: os.environ.get(k) for k in keys}

    def test_inherited_database_path_cannot_redirect_scratch_db(self):
        before = self._snapshot_env()
        sentinel_dir = tempfile.mkdtemp(prefix="nilive-sentinel-prod-")
        sentinel_db = os.path.join(sentinel_dir, "do_not_touch_prod.db")
        try:
            inherited = dict(os.environ)
            inherited["DATABASE_PATH"] = sentinel_db
            inherited["NERO_ENVIRONMENT"] = "production"

            report = _run_isolated_probe(full=False, base_env=inherited)

            self.assertEqual(report["resolved_database_path"], report["expected_db_path"])
            self.assertNotEqual(report["resolved_database_path"], os.path.abspath(sentinel_db))
            self.assertFalse(
                os.path.exists(sentinel_db),
                "Inherited DATABASE_PATH sentinel file must never be created or touched",
            )
            self.assertTrue(report["scratch_db_exists"])
            self.assertEqual(self._snapshot_env(), before)
        finally:
            shutil.rmtree(sentinel_dir, ignore_errors=True)

    def test_inherited_staging_environment_cannot_redirect_scratch_db(self):
        before = self._snapshot_env()
        sentinel_dir = tempfile.mkdtemp(prefix="nilive-sentinel-staging-")
        sentinel_prod = os.path.join(sentinel_dir, "do_not_touch_prod.db")
        sentinel_staging = os.path.join(sentinel_dir, "do_not_touch_staging.db")
        try:
            inherited = dict(os.environ)
            inherited["NERO_ENVIRONMENT"] = "staging"
            inherited["DATABASE_PATH"] = sentinel_prod
            inherited["STAGING_DATABASE_PATH"] = sentinel_staging

            report = _run_isolated_probe(full=False, base_env=inherited)

            self.assertEqual(report["nero_environment"], "production")
            self.assertEqual(report["resolved_database_path"], report["expected_db_path"])
            self.assertNotEqual(report["resolved_database_path"], os.path.abspath(sentinel_staging))
            self.assertNotEqual(report["resolved_database_path"], os.path.abspath(sentinel_prod))
            self.assertFalse(
                os.path.exists(sentinel_staging),
                "Inherited STAGING_DATABASE_PATH sentinel file must never be created or touched",
            )
            self.assertFalse(
                os.path.exists(sentinel_prod),
                "Inherited DATABASE_PATH sentinel file must never be created or touched",
            )
            self.assertFalse(report["unused_staging_exists"])
            self.assertTrue(report["scratch_db_exists"])
            self.assertEqual(self._snapshot_env(), before)
        finally:
            shutil.rmtree(sentinel_dir, ignore_errors=True)

    def test_db_binding_guard_fails_safely_on_mismatch(self):
        scratch_dir = tempfile.mkdtemp(prefix="nilive-guard-check-")
        try:
            expected_db = os.path.join(scratch_dir, "scratch.db")
            wrong_mod = SimpleNamespace(NERO_ENVIRONMENT="production", DB_PATH="/app/data/nero.db")
            good_mod = SimpleNamespace(NERO_ENVIRONMENT="production", DB_PATH=expected_db)
            staging_mod = SimpleNamespace(NERO_ENVIRONMENT="staging", DB_PATH=expected_db)

            with self.assertRaises(RuntimeError):
                _assert_scratch_db_binding(
                    expected_scratch_db=expected_db,
                    scratch_dir=scratch_dir,
                    db_config_mod=good_mod,
                    database_mod=wrong_mod,
                )

            with self.assertRaises(RuntimeError):
                _assert_scratch_db_binding(
                    expected_scratch_db=expected_db,
                    scratch_dir=scratch_dir,
                    db_config_mod=staging_mod,
                    database_mod=good_mod,
                )

            _assert_scratch_db_binding(
                expected_scratch_db=expected_db,
                scratch_dir=scratch_dir,
                db_config_mod=good_mod,
                database_mod=good_mod,
                main_mod=good_mod,
            )
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)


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

        grp = app_commands.Group(name="future_group", description="grp")
        grp.add_command(app_commands.Command(name="sub", description="sub", callback=_noop))
        tree.add_command(grp)
        self.assertEqual(grp.default_permissions, discord.Permissions())
        self.assertEqual(grp.to_dict(tree)["default_member_permissions"], 0)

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
