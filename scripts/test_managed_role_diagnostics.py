"""Regression test: managed-role warnings must name the actual Discord
category (Booster role / bot role / integration / linked role) instead of
the old generic "is managed by an integration" message, which sent people
looking for a third-party bot when the role was often Discord's own
Server Booster role. Run directly: python scripts/test_managed_role_diagnostics.py
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

sys.path.insert(0, ".")
os.environ.setdefault("OWNER_ID", "999999999")
from utils.permissions import check_bot_role_position  # noqa: E402


def _guild(bot_perms=True):
    bot_member = SimpleNamespace(
        guild_permissions=SimpleNamespace(administrator=False, manage_roles=bot_perms),
        id=1, top_role=SimpleNamespace(name="Nero"),
    )
    return SimpleNamespace(me=bot_member, owner_id=999)


def _managed_role(name, *, premium=False, bot_id=None, integration_id=None,
                  guild_connection=False, subscription_listing_id=None):
    tags = MagicMock()
    tags.is_premium_subscriber.return_value = premium
    tags.is_bot_managed.return_value = bot_id is not None
    tags.bot_id = bot_id
    tags.is_integration.return_value = integration_id is not None
    tags.integration_id = integration_id
    tags.is_guild_connection.return_value = guild_connection
    tags.subscription_listing_id = subscription_listing_id
    # No is_assignable() on this fake role, so check_bot_role_position falls
    # through to the explicit `role.managed` fallback path, which is the
    # one every currently installed discord.py version will actually hit
    # for a plain managed-role object without a working is_assignable().
    return SimpleNamespace(id=42, name=name, managed=True, tags=tags)


class ManagedRoleDiagnosticsTests(unittest.TestCase):
    def test_booster_role_names_itself_as_booster(self):
        ok, msg = check_bot_role_position(_guild(), _managed_role("Void", premium=True))
        self.assertFalse(ok)
        self.assertIn("Server Booster role", msg)
        self.assertNotIn("an integration", msg)

    def test_bot_role_names_the_bot_id(self):
        ok, msg = check_bot_role_position(
            _guild(), _managed_role("MEE6", bot_id=123456))
        self.assertFalse(ok)
        self.assertIn("bot/app", msg)
        self.assertIn("123456", msg)

    def test_integration_role_names_the_integration_id(self):
        ok, msg = check_bot_role_position(
            _guild(), _managed_role("Twitch Subscriber", integration_id=987))
        self.assertFalse(ok)
        self.assertIn("integration", msg)
        self.assertIn("987", msg)

    def test_unreadable_tags_fall_back_to_generic_safe_message(self):
        role = _managed_role("Mystery")
        role.tags.is_premium_subscriber.side_effect = Exception("boom")
        ok, msg = check_bot_role_position(_guild(), role)
        self.assertFalse(ok)
        self.assertIn("managed by Discord", msg)


if __name__ == "__main__":
    unittest.main()
