"""Priority fix: /convert and /trade must be usable by every ordinary member.

Scope: only these two commands. This test file does NOT re-verify the
command-tree registration/serialization details (default_permissions=None,
payload default_member_permissions=None) for them — that generic check
already runs for every name in EXPECTED_PUBLIC_SLASH_COMMANDS inside
tests/test_slash_command_default_permissions.py, and convert/trade are now
part of that set. This file covers the two things that test doesn't:

1. utils.command_gating.resolve_command_default_access() — the runtime
   default-access gate used by the dashboard/command_toggles path when no
   explicit per-guild row exists — must resolve both to "public", not
   "admin_only".
2. An ordinary, non-administrator member with no stored command_toggles row
   and no stored command_access_policies row for either command must be
   allowed to run it (utils.command_gating.evaluate_toggle_row), while an
   independent advanced restriction (a disabled-role blacklist) on the same
   row is still honored and not silently bypassed by this fix.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Same minimal, no-real-credential env main.py needs at import time, matching
# tests/test_startup_command_sync.py's existing pattern for in-process import.
os.environ.setdefault("OWNER_ID", "704453350384730237")
os.environ.setdefault(
    "DATABASE_PATH", os.path.join(tempfile.gettempdir(), "nilive-public-convert-trade-scratch.db")
)
os.environ.setdefault("DISCORD_TOKEN", "test.token.value-with-no-credential")

import main  # noqa: E402  (ensures sys.modules["main"].NeroCommandTree is live)
from utils import command_gating  # noqa: E402

GUILD_ID = 555555555555555555
GUILD_OWNER_ID = 666666666666666666
ORDINARY_MEMBER_ID = 111111111111111111
BLOCKED_ROLE = 777777777777777777
CHANNEL_ID = 888888888888888888


def ordinary_member(*, roles=()):
    return SimpleNamespace(
        id=ORDINARY_MEMBER_ID,
        roles=[SimpleNamespace(id=r) for r in roles],
        guild_permissions=SimpleNamespace(administrator=False),
    )


class PublicAllowlistMembershipTests(unittest.TestCase):
    def test_convert_and_trade_are_in_the_live_allowlist(self):
        self.assertIn("convert", main.NeroCommandTree.PUBLIC_SLASH_COMMANDS)
        self.assertIn("trade", main.NeroCommandTree.PUBLIC_SLASH_COMMANDS)


class RuntimeDefaultAccessGateTests(unittest.TestCase):
    """resolve_command_default_access() must resolve both to 'public'."""

    def test_convert_resolves_public(self):
        self.assertEqual(command_gating.resolve_command_default_access("convert"), "public")

    def test_trade_resolves_public(self):
        self.assertEqual(command_gating.resolve_command_default_access("trade"), "public")


class OrdinaryMemberCanUseBothWithNoStoredRowTests(unittest.TestCase):
    """No command_toggles row, no command_access_policies row -> native default applies."""

    def test_ordinary_member_can_use_convert(self):
        allowed, _ = command_gating.evaluate_toggle_row(
            None, GUILD_ID, "convert", ordinary_member(), CHANNEL_ID, GUILD_OWNER_ID, {},
            default_access="public",
        )
        self.assertTrue(allowed)

    def test_ordinary_member_can_use_trade(self):
        allowed, _ = command_gating.evaluate_toggle_row(
            None, GUILD_ID, "trade", ordinary_member(), CHANNEL_ID, GUILD_OWNER_ID, {},
            default_access="public",
        )
        self.assertTrue(allowed)

    def test_non_administrator_identity_is_not_special_cased(self):
        """Same ordinary member, re-asserted explicitly as non-administrator,
        for both commands — nothing about this fix depends on the caller
        secretly being privileged."""
        member = ordinary_member()
        self.assertFalse(member.guild_permissions.administrator)
        for name in ("convert", "trade"):
            allowed, _ = command_gating.evaluate_toggle_row(
                None, GUILD_ID, name, member, CHANNEL_ID, GUILD_OWNER_ID, {},
                default_access="public",
            )
            self.assertTrue(allowed, f"/{name} must be usable by a non-administrator member")


class IndependentAdvancedRestrictionsStillEnforcedTests(unittest.TestCase):
    """This fix only changes the *default*. An explicit, independently-set
    advanced restriction (e.g. a disabled-role blacklist) on the same
    command_toggles row must still be honored, not bypassed."""

    def _row(self, *, disabled_roles):
        # Shape evaluate_toggle_row unpacks: enabled, allowed_roles,
        # allowed_channels, owner_only, cooldown_seconds,
        # bypass_cooldown_roles, error_message, enabled_roles,
        # disabled_roles, enabled_channels, disabled_channels.
        return (1, None, None, 0, 0, None, None, None, disabled_roles, None, None)

    def test_blocked_role_member_still_denied_for_convert(self):
        row = self._row(disabled_roles='["%d"]' % BLOCKED_ROLE)
        allowed, _ = command_gating.evaluate_toggle_row(
            row, GUILD_ID, "convert", ordinary_member(roles=(BLOCKED_ROLE,)), CHANNEL_ID,
            GUILD_OWNER_ID, {}, default_access="public",
        )
        self.assertFalse(allowed)

    def test_blocked_role_member_still_denied_for_trade(self):
        row = self._row(disabled_roles='["%d"]' % BLOCKED_ROLE)
        allowed, _ = command_gating.evaluate_toggle_row(
            row, GUILD_ID, "trade", ordinary_member(roles=(BLOCKED_ROLE,)), CHANNEL_ID,
            GUILD_OWNER_ID, {}, default_access="public",
        )
        self.assertFalse(allowed)

    def test_member_without_the_blocked_role_is_unaffected(self):
        row = self._row(disabled_roles='["%d"]' % BLOCKED_ROLE)
        allowed, _ = command_gating.evaluate_toggle_row(
            row, GUILD_ID, "convert", ordinary_member(roles=()), CHANNEL_ID,
            GUILD_OWNER_ID, {}, default_access="public",
        )
        self.assertTrue(allowed)


if __name__ == "__main__":
    unittest.main()
