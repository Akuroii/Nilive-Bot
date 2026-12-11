"""Focused regression tests for the /convert and /trade access fix.

Three layers are asserted, independently of the live-boot suite in
``tests/test_slash_command_default_permissions.py``:

1. ``NeroCommandTree.PUBLIC_SLASH_COMMANDS`` contains exactly the approved
   eleven names (the previous nine + convert + trade).
2. ``utils.command_gating.resolve_command_default_access`` resolves both to
   ``"public"`` both from a registered command object *and* from the AST
   fallback used when ``main`` is not imported (the alias path).
3. ``utils.command_gating.evaluate_toggle_row`` allows an ordinary,
   non-Administrator member and still denies them for admin-only commands,
   while independent restrictions (owner_only, disabled_roles, channels) keep
   working. ``scripts/audit_public_command_access.py`` reports the same
   blocking layers from already-collected live/DB data (no network).

Run:
    python tests/test_convert_trade_public_access.py
    python -m pytest -q tests/test_convert_trade_public_access.py
"""
from __future__ import annotations

import ast
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Database isolation: an uninitialised scratch file, never production.
_SCRATCH = tempfile.mkdtemp(prefix="nilive-convert-trade-")
os.environ.update(
    {
        "DATABASE_PATH": os.path.join(_SCRATCH, "scratch.db"),
        "NERO_ENVIRONMENT": "production",
        "STAGING_DATABASE_PATH": os.path.join(_SCRATCH, "unused_staging.db"),
        "SECONDARY_BACKUP_DIR": "",
        "OWNER_ID": "704453350384730237",
        "DEV_ID": "704453350384730238",
        "DISCORD_TOKEN": "M" * 24 + "." + "A" * 6 + "." + "B" * 30,
    }
)

import discord  # noqa: E402
from discord import app_commands  # noqa: E402

from utils import command_gating  # noqa: E402

GUILD_ID = 900000000000000001
OWNER_ID = 704453350384730237
MEMBER_ID = 400000000000000001
CHANNEL_ID = 800000000000000003
DENIED_ROLE_ID = 700000000000000009
ALLOWED_ROLE_ID = 700000000000000010

EXPECTED_PUBLIC = frozenset(
    {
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
    }
)


def _tree_class():
    """Load ``NeroCommandTree`` with only ``discord`` in its namespace (AST-isolated)."""
    path = REPO_ROOT / "main.py"
    parsed = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    node = next(
        n for n in parsed.body if isinstance(n, ast.ClassDef) and n.name == "NeroCommandTree"
    )
    namespace = {"discord": discord}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), namespace)
    return namespace["NeroCommandTree"]


def _tree():
    return _tree_class()(
        SimpleNamespace(http=object(), _connection=SimpleNamespace(_command_tree=None))
    )


def _member(*, role_ids=(), administrator=False):
    return SimpleNamespace(
        id=MEMBER_ID,
        guild=SimpleNamespace(id=GUILD_ID, owner_id=OWNER_ID, roles=[]),
        guild_permissions=discord.Permissions(administrator=administrator),
        roles=[
            SimpleNamespace(
                id=rid,
                permissions=discord.Permissions(administrator=administrator),
            )
            for rid in role_ids
        ],
    )


def _gate(command_name, *, member=None, row=None, policy=None, channel_id=CHANNEL_ID,
          default_access=None):
    if default_access is None:
        default_access = command_gating.resolve_command_default_access(command_name)
    return command_gating.evaluate_toggle_row(
        row,
        GUILD_ID,
        command_name,
        member if member is not None else _member(),
        channel_id,
        OWNER_ID,
        {},
        1000.0,
        access_policy=policy,
        default_access=default_access,
        guild=SimpleNamespace(id=GUILD_ID, owner_id=OWNER_ID, roles=[]),
    )


class PublicAllowlistTests(unittest.TestCase):
    def test_allowlist_is_the_approved_eleven(self):
        self.assertEqual(set(_tree_class().PUBLIC_SLASH_COMMANDS), set(EXPECTED_PUBLIC))

    def test_convert_and_trade_get_no_admin_default_permissions(self):
        async def _noop(interaction):  # pragma: no cover - never invoked
            pass

        tree = _tree()
        for name in ("convert", "trade"):
            cmd = app_commands.Command(name=name, description=name, callback=_noop)
            tree.add_command(cmd)
            self.assertIsNone(cmd.default_permissions, f"/{name} default_permissions")
            self.assertIsNone(
                cmd.to_dict(tree)["default_member_permissions"],
                f"/{name} serialized default_member_permissions",
            )

    def test_every_other_command_still_fails_closed(self):
        async def _noop(interaction):  # pragma: no cover - never invoked
            pass

        tree = _tree()
        cmd = app_commands.Command(name="kick", description="kick", callback=_noop)
        tree.add_command(cmd)
        self.assertEqual(cmd.default_permissions, discord.Permissions())
        self.assertEqual(cmd.to_dict(tree)["default_member_permissions"], 0)


class RuntimeDefaultAccessTests(unittest.TestCase):
    def test_resolves_public_from_ast_fallback(self):
        """The alias path resolves without importing main."""
        sys.modules.pop("main", None)
        for name in ("convert", "trade"):
            self.assertEqual(command_gating.resolve_command_default_access(name), "public")

    def test_resolves_public_from_registered_command_object(self):
        async def _noop(interaction):  # pragma: no cover - never invoked
            pass

        tree = _tree()
        cmd = app_commands.Command(name="convert", description="c", callback=_noop)
        tree.add_command(cmd)
        self.assertEqual(
            command_gating.resolve_command_default_access(
                "convert", tree=tree, command_obj=cmd
            ),
            "public",
        )

    def test_registration_default_wins_over_the_allowlist(self):
        """The live object's default_permissions is authoritative, not the name list."""
        async def _noop(interaction):  # pragma: no cover - never invoked
            pass

        tree = _tree()
        # A pre-set (stale) admin-only default on a public name is NOT cleared by
        # the tree: registration metadata stays authoritative, so this reports
        # admin_only rather than pretending the name list alone grants access.
        # Nothing in this repo pre-sets default_permissions except
        # /dev_leave_guild, and a reload rebuilds these objects from scratch.
        stale = app_commands.Command(name="convert", description="c", callback=_noop)
        stale.default_permissions = discord.Permissions()
        tree.add_command(stale, override=True)
        self.assertEqual(
            command_gating.resolve_command_default_access(
                "convert", tree=tree, command_obj=stale
            ),
            "admin_only",
        )

        fresh = app_commands.Command(name="trade", description="t", callback=_noop)
        tree.add_command(fresh)
        self.assertIsNone(fresh.default_permissions)
        self.assertEqual(
            command_gating.resolve_command_default_access(
                "trade", tree=tree, command_obj=fresh
            ),
            "public",
        )

        rigid = app_commands.Command(name="kick", description="k", callback=_noop)
        rigid.default_permissions = discord.Permissions()
        self.assertEqual(
            command_gating.resolve_command_default_access(
                "kick", tree=tree, command_obj=rigid
            ),
            "admin_only",
        )

    def test_alias_path_matches_slash_path_for_every_command(self):
        """cogs/command_aliases.py resolves through the same tree, so verdicts agree."""
        async def _noop(interaction):  # pragma: no cover - never invoked
            pass

        tree = _tree()
        expected = {}
        for name in ("convert", "trade", "kick", "addcoins"):
            tree.add_command(app_commands.Command(name=name, description=name, callback=_noop))
            expected[name] = command_gating.resolve_command_default_access(
                name, tree=tree
            )
        self.assertEqual(expected["convert"], "public")
        self.assertEqual(expected["trade"], "public")
        self.assertEqual(expected["kick"], "admin_only")
        self.assertEqual(expected["addcoins"], "admin_only")

    def test_unknown_command_still_fails_closed(self):
        self.assertEqual(
            command_gating.resolve_command_default_access("brand_new_cmd"), "unknown"
        )


class OrdinaryMemberGateTests(unittest.TestCase):
    def test_ordinary_member_allowed_for_convert_and_trade(self):
        for name in ("convert", "trade"):
            allowed, message = _gate(name)
            self.assertTrue(allowed, f"/{name} denied: {message}")
            self.assertIsNone(message)

    def test_ordinary_member_still_denied_for_admin_commands(self):
        for name in ("kick", "addcoins", "setxp"):
            allowed, message = _gate(name)
            self.assertFalse(allowed, f"/{name} must stay admin-only")
            self.assertEqual(message, "You don't have permission to use this command.")

    def test_everyone_policy_keeps_the_commands_usable(self):
        for name in ("convert", "trade"):
            allowed, message = _gate(name, policy=("everyone", "[]"))
            self.assertTrue(allowed, f"/{name} denied under Everyone policy: {message}")

    def test_owner_only_restriction_is_preserved_and_reported(self):
        row = (1, None, None, 1, 0, None, None, None, None, None, None)  # owner_only=1
        for name in ("convert", "trade"):
            allowed, message = _gate(name, row=row)
            self.assertFalse(allowed)
            self.assertEqual(message, "This command is restricted to the server owner.")

    def test_disabled_roles_restriction_is_preserved(self):
        row = (1, None, None, 0, 0, None, None, None, f'["{DENIED_ROLE_ID}"]', None, None)
        denied_member = _member(role_ids=[DENIED_ROLE_ID])
        for name in ("convert", "trade"):
            allowed, message = _gate(name, member=denied_member, row=row)
            self.assertFalse(allowed, f"/{name} ignored disabled_roles")
            self.assertEqual(message, "You don't have permission to use this command.")
            # An unrelated role is unaffected: the fix must not widen blindly.
            allowed_ok, _ = _gate(name, member=_member(role_ids=[ALLOWED_ROLE_ID]), row=row)
            self.assertTrue(allowed_ok)

    def test_channel_restriction_is_preserved(self):
        row = (1, None, None, 0, 0, None, None, None, None, None, f'["{CHANNEL_ID}"]')
        for name in ("convert", "trade"):
            allowed, message = _gate(name, row=row)
            self.assertFalse(allowed, f"/{name} ignored disabled_channels")
            self.assertEqual(message, "This command can't be used in this channel.")
            allowed_elsewhere, _ = _gate(name, row=row, channel_id=CHANNEL_ID + 1)
            self.assertTrue(allowed_elsewhere)

    def test_disabled_command_is_preserved(self):
        row = (0, None, None, 0, 0, None, None, None, None, None, None)
        for name in ("convert", "trade"):
            allowed, _ = _gate(name, row=row)
            self.assertFalse(allowed)

    def test_administrator_policy_override_still_denies_members(self):
        for name in ("convert", "trade"):
            allowed, _ = _gate(name, policy=("administrators", "[]"))
            self.assertFalse(allowed)

    def test_administrators_keep_access(self):
        for name in ("convert", "trade"):
            allowed, _ = _gate(name, member=_member(administrator=True))
            self.assertTrue(allowed)


class AuditHelperVerdictTests(unittest.TestCase):
    """The read-only audit must name the same blocking layers the bot enforces."""

    def _verdict(self, *, local=None, command=None, member_role_ids=(), perms=0):
        from scripts.audit_public_command_access import member_verdict

        return member_verdict(
            command=command
            or {
                "id": "100",
                "type": 1,
                "default_member_permissions": None,
                "guild_overrides": [],
            },
            local=local or {},
            application_level_overrides=[],
            member_id=MEMBER_ID,
            member_role_ids=set(member_role_ids),
            member_guild_perms=perms,
            is_guild_owner=False,
            channel_id=CHANNEL_ID,
            guild_id=GUILD_ID,
        )

    def test_admin_only_discord_default_is_reported_as_blocking(self):
        verdict = self._verdict(
            command={
                "id": "100",
                "type": 1,
                "default_member_permissions": "0",
                "guild_overrides": [],
            }
        )
        self.assertFalse(verdict["discord_visible"])
        self.assertFalse(verdict["usable"])

    def test_public_default_with_no_local_rules_is_usable(self):
        verdict = self._verdict()
        self.assertTrue(verdict["discord_visible"])
        self.assertTrue(verdict["usable"], verdict["blocking_reasons"])

    def test_local_restrictions_are_enumerated(self):
        verdict = self._verdict(
            local={
                "command_access_policies": {
                    "access_mode": "roles",
                    "role_ids_json": f'["{ALLOWED_ROLE_ID}"]',
                },
                "command_toggles": {
                    "enabled": 1,
                    "owner_only": 1,
                    "disabled_roles": None,
                    "enabled_roles": None,
                    "allowed_roles": None,
                    "disabled_channels": None,
                    "enabled_channels": None,
                    "allowed_channels": None,
                    "cooldown_seconds": 60,
                },
            }
        )
        self.assertFalse(verdict["usable"])
        joined = " | ".join(verdict["blocking_reasons"])
        self.assertIn("owner_only", joined)
        self.assertIn("cooldown_seconds", joined)


if __name__ == "__main__":
    unittest.main(verbosity=2)
