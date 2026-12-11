"""Only Server Owner: execution gate (utils.command_gating) and the
server-side configuration-authority guard on /api/commands/owner-only/<cmd>.

Two layers, tested separately, matching the implementation:
  - Execution: utils.command_gating.evaluate_toggle_row, unit-tested directly
    against a command_toggles row tuple — fast, precise, no Flask needed.
  - Configuration authority: dashboard/app.py's api_command_owner_only_save,
    tested through the real Flask test client + a disposable sqlite DB,
    reusing the existing Phase-2 test harness (tests/test_command_access_engine.py).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_command_access_engine as base  # noqa: E402
from utils import command_gating  # noqa: E402

GUILD_ID = 222222222222222222
REAL_GUILD_OWNER = 444444444444444444      # matches base.GUILD_OWNER_ID's role in this suite
CONFIGURED_DEV_A = 777000000000000001
CONFIGURED_DEV_B = 777000000000000002
OWNER_ID_ALONE = 888000000000000001        # "the bot owner", NOT the guild owner, NOT a configured dev
ANOTHER_ADMIN = 999000000000000001         # a different Discord Administrator
ORDINARY_MEMBER = 111000000000000001
ALLOWED_ROLE_MEMBER = 111000000000000002
BLOCKED_ROLE_MEMBER = 111000000000000003
ALLOWED_ROLE = 300000000000000001
BLOCKED_ROLE = 300000000000000002
RESTRICTED_CHANNEL = 400000000000000001
OPEN_CHANNEL = 400000000000000002


def member(user_id, roles=()):
    return SimpleNamespace(id=user_id, roles=[SimpleNamespace(id=r) for r in roles])


def owner_only_row(
    *,
    enabled=1,
    allowed_roles=None,
    allowed_channels=None,
    cooldown_seconds=0,
    bypass_cooldown_roles=None,
    error_message=None,
    enabled_roles=None,
    disabled_roles=None,
    enabled_channels=None,
    disabled_channels=None,
):
    """A command_toggles row with owner_only=1, the shape evaluate_toggle_row unpacks."""
    return (
        enabled, allowed_roles, allowed_channels, 1, cooldown_seconds,
        bypass_cooldown_roles, error_message, enabled_roles, disabled_roles,
        enabled_channels, disabled_channels,
    )


class OnlyServerOwnerExecutionGateTests(unittest.TestCase):
    """utils.command_gating.evaluate_toggle_row with owner_only=1."""

    def setUp(self):
        patcher = patch.object(
            command_gating, "ONLY_OWNER_DEV_IDS", frozenset({CONFIGURED_DEV_A, CONFIGURED_DEV_B})
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def evaluate(self, user_id, *, roles=(), channel_id=OPEN_CHANNEL, row=None, access_policy=None):
        return command_gating.evaluate_toggle_row(
            row if row is not None else owner_only_row(),
            GUILD_ID,
            "nukeserver",
            member(user_id, roles),
            channel_id,
            REAL_GUILD_OWNER,
            {},
            access_policy=access_policy,
        )

    # ── the five identities from the user's table ───────────────────────

    def test_actual_guild_owner_allowed(self):
        allowed, _ = self.evaluate(REAL_GUILD_OWNER)
        self.assertTrue(allowed)

    def test_configured_dev_id_allowed_without_administrator(self):
        # No roles at all — not an Administrator in this guild, not the owner.
        allowed, _ = self.evaluate(CONFIGURED_DEV_A, roles=())
        self.assertTrue(allowed)
        allowed, _ = self.evaluate(CONFIGURED_DEV_B, roles=())
        self.assertTrue(allowed)

    def test_owner_id_alone_denied(self):
        """The bot's OWNER_ID, when NOT also the guild owner and NOT in the
        explicit dev set, must be denied — OWNER_ID gets no exception here."""
        allowed, msg = self.evaluate(OWNER_ID_ALONE)
        self.assertFalse(allowed)
        self.assertIn("restricted to the server owner", msg)

    def test_another_administrator_denied(self):
        allowed, _ = self.evaluate(ANOTHER_ADMIN)
        self.assertFalse(allowed)

    def test_ordinary_member_denied(self):
        allowed, _ = self.evaluate(ORDINARY_MEMBER)
        self.assertFalse(allowed)

    def test_allowed_role_member_still_denied(self):
        """Being on an otherwise-allowed role list does not help here —
        owner_only is evaluated before any role-based audience check."""
        row = owner_only_row(enabled_roles='["%d"]' % ALLOWED_ROLE)
        allowed, _ = self.evaluate(ALLOWED_ROLE_MEMBER, roles=(ALLOWED_ROLE,), row=row)
        self.assertFalse(allowed)

    def test_blocked_role_member_denied_by_owner_only_not_blocklist(self):
        """An ordinary member who ALSO holds a blocked role is denied either
        way, but specifically by the owner_only gate, not the blocklist."""
        row = owner_only_row(disabled_roles='["%d"]' % BLOCKED_ROLE)
        allowed, msg = self.evaluate(BLOCKED_ROLE_MEMBER, roles=(BLOCKED_ROLE,), row=row)
        self.assertFalse(allowed)
        self.assertIn("restricted to the server owner", msg)

    def test_authorized_owner_bypasses_blocked_role(self):
        """The real owner (or configured dev) is a higher privilege tier than
        Discord Administrator for this command, on purpose: even holding a
        role that is on this command's own blocklist does not stop them."""
        row = owner_only_row(disabled_roles='["%d"]' % BLOCKED_ROLE)
        allowed, _ = self.evaluate(REAL_GUILD_OWNER, roles=(BLOCKED_ROLE,), row=row)
        self.assertTrue(allowed)
        allowed, _ = self.evaluate(CONFIGURED_DEV_A, roles=(BLOCKED_ROLE,), row=row)
        self.assertTrue(allowed)

    def test_authorized_owner_bypasses_access_policy(self):
        """owner_only is authoritative over any stored Command Visibility
        policy on the same row, including one that would otherwise exclude
        this exact identity (here: a 'roles' policy naming a role neither
        the owner nor the dev holds)."""
        allowed, _ = self.evaluate(
            REAL_GUILD_OWNER,
            access_policy=("roles", '["%d"]' % ALLOWED_ROLE),
        )
        self.assertTrue(allowed)
        allowed, _ = self.evaluate(
            CONFIGURED_DEV_A,
            access_policy=("roles", '["%d"]' % ALLOWED_ROLE),
        )
        self.assertTrue(allowed)

    # ── channels and cooldowns remain enforced ──────────────────────────

    def test_channel_restriction_still_enforced_for_owner(self):
        row = owner_only_row(disabled_channels='["%d"]' % RESTRICTED_CHANNEL)
        allowed, _ = self.evaluate(REAL_GUILD_OWNER, channel_id=RESTRICTED_CHANNEL, row=row)
        self.assertFalse(allowed)
        allowed, _ = self.evaluate(REAL_GUILD_OWNER, channel_id=OPEN_CHANNEL, row=row)
        self.assertTrue(allowed)

    def test_channel_restriction_still_enforced_for_dev(self):
        row = owner_only_row(enabled_channels='["%d"]' % OPEN_CHANNEL)
        allowed, _ = self.evaluate(CONFIGURED_DEV_A, channel_id=RESTRICTED_CHANNEL, row=row)
        self.assertFalse(allowed)
        allowed, _ = self.evaluate(CONFIGURED_DEV_A, channel_id=OPEN_CHANNEL, row=row)
        self.assertTrue(allowed)

    def test_cooldown_bucket_still_applies_to_authorized_owner(self):
        row = owner_only_row(cooldown_seconds=30)
        cooldowns = {}
        allowed1, _ = command_gating.evaluate_toggle_row(
            row, GUILD_ID, "nukeserver", member(REAL_GUILD_OWNER), OPEN_CHANNEL,
            REAL_GUILD_OWNER, cooldowns, now=1000.0,
        )
        self.assertTrue(allowed1)
        allowed2, msg2 = command_gating.evaluate_toggle_row(
            row, GUILD_ID, "nukeserver", member(REAL_GUILD_OWNER), OPEN_CHANNEL,
            REAL_GUILD_OWNER, cooldowns, now=1005.0,
        )
        self.assertFalse(allowed2)
        self.assertIsNotNone(msg2)

    # ── DEV_ID missing: no exception, and specifically no OWNER_ID fallback ──

    def test_dev_id_missing_means_no_developer_exception_at_all(self):
        with patch.object(command_gating, "ONLY_OWNER_DEV_IDS", frozenset()):
            allowed, _ = self.evaluate(CONFIGURED_DEV_A)
            self.assertFalse(allowed, "no ONLY_OWNER_DEV_IDS configured -> no developer exception")
            allowed, _ = self.evaluate(OWNER_ID_ALONE)
            self.assertFalse(
                allowed,
                "DEV_ID absent must NOT fall back to OWNER_ID for this tier "
                "(unlike the general DEV_DISCORD_IDS helper elsewhere in Nero)",
            )
            allowed, _ = self.evaluate(REAL_GUILD_OWNER)
            self.assertTrue(allowed, "the real guild owner is unaffected by DEV_ID configuration")

    # ── no guild context ─────────────────────────────────────────────────

    def test_no_guild_owner_denies_non_dev(self):
        allowed, _ = command_gating.evaluate_toggle_row(
            owner_only_row(), GUILD_ID, "nukeserver", member(ORDINARY_MEMBER),
            OPEN_CHANNEL, None, {},
        )
        self.assertFalse(allowed)

    def test_no_guild_owner_still_allows_configured_dev(self):
        """A configured developer does not need a guild owner to compare
        against — bot-wide trust, consistent with DEV_ID elsewhere in Nero."""
        allowed, _ = command_gating.evaluate_toggle_row(
            owner_only_row(), GUILD_ID, "nukeserver", member(CONFIGURED_DEV_A),
            OPEN_CHANNEL, None, {},
        )
        self.assertTrue(allowed)

    # ── existing owner_only=1 rows (pre-dating this feature) ────────────

    def test_preexisting_owner_only_row_with_other_legacy_fields_set(self):
        """A row that already had owner_only=1 plus unrelated legacy fields
        (cooldown, aliases-adjacent columns) keeps behaving correctly, and
        those other fields are not disturbed by this code path at all —
        evaluate_toggle_row never writes anything."""
        row = owner_only_row(
            cooldown_seconds=15,
            enabled_roles='["%d"]' % ALLOWED_ROLE,  # inert: owner_only skips this
            disabled_roles='["%d"]' % BLOCKED_ROLE,  # inert for the owner/dev too
        )
        allowed, _ = self.evaluate(REAL_GUILD_OWNER, row=row)
        self.assertTrue(allowed)
        allowed, _ = self.evaluate(ORDINARY_MEMBER, row=row)
        self.assertFalse(allowed)


class OnlyServerOwnerConfigAuthorityTests(base._BasePhase2TestCase):
    """/api/commands/owner-only/<command>: only the real guild owner may call it."""

    def setUp(self):
        super().setUp()
        import dashboard.permissions as dash_perms
        self.dash_perms = dash_perms

    def _set(self, *, user_id, enabled=True, command="nukeserver"):
        csrf = self._login_session(user_id=user_id, guild_id=base.GUILD_A)
        return self.client.post(
            f"/api/commands/owner-only/{command}",
            headers={"X-Guild-ID": str(base.GUILD_A), "X-CSRF-Token": csrf},
            json={"owner_only": enabled},
        )

    def _owner_only_in_db(self, command="nukeserver"):
        import sqlite3
        con = sqlite3.connect(self.db_path)
        try:
            row = con.execute(
                "SELECT owner_only FROM command_toggles WHERE guild_id=? AND command_name=?",
                (base.GUILD_A, command),
            ).fetchone()
        finally:
            con.close()
        return bool(row and row[0])

    def test_actual_guild_owner_can_enable(self):
        response = self._set(user_id=base.GUILD_OWNER_ID, enabled=True)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertTrue(self._owner_only_in_db())

    def test_actual_guild_owner_can_remove(self):
        self._set(user_id=base.GUILD_OWNER_ID, enabled=True)
        response = self._set(user_id=base.GUILD_OWNER_ID, enabled=False)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertFalse(self._owner_only_in_db())

    def test_another_administrator_cannot_change_it(self):
        response = self._set(user_id=base.ADMIN_USER_ID, enabled=True)
        self.assertEqual(response.status_code, 403, response.get_json())
        self.assertEqual(response.get_json().get("code"), "only_guild_owner_can_change_owner_only")
        self.assertFalse(self._owner_only_in_db())

    def test_trusted_super_admin_without_being_the_guild_owner_cannot_change_it(self):
        """A session with full bot-wide trust (OWNER_ID/DEV_ID-equivalent)
        still cannot configure this unless that same Discord account is
        independently this guild's actual owner — configuration authority is
        deliberately narrower than normal dashboard/trust permission."""
        trusted_but_not_owner = 696969000000000001
        with patch.object(
            self.dash_perms, "is_trusted_super_admin", lambda uid: uid == trusted_but_not_owner
        ):
            response = self._set(user_id=trusted_but_not_owner, enabled=True)
        self.assertEqual(response.status_code, 403, response.get_json())
        self.assertFalse(self._owner_only_in_db())

    def test_unauthorized_attempt_does_not_change_existing_setting(self):
        self._set(user_id=base.GUILD_OWNER_ID, enabled=True)
        self._set(user_id=base.ADMIN_USER_ID, enabled=False)
        self.assertTrue(self._owner_only_in_db(), "a denied request must not have cleared it")

    def test_missing_field_is_a_plain_bad_request(self):
        csrf = self._login_session(user_id=base.GUILD_OWNER_ID, guild_id=base.GUILD_A)
        response = self.client.post(
            "/api/commands/owner-only/nukeserver",
            headers={"X-Guild-ID": str(base.GUILD_A), "X-CSRF-Token": csrf},
            json={},
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
