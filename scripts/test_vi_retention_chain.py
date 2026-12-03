"""N1 regression: exercise the REAL retention/entitlement call chain —
reconcile_role_retentions -> other_role_entitlement -> prestige_role_entitled_ids
-> get_effective_prestige -> _reconcile_vi_activation — not just one function
in isolation. Covers: a genuinely entitled member is preserved, an initial
member-resolution failure keeps everything untouched, and uncertain/stale
membership evidence never destroys the underlying VI activation row (though
it is documented below where it still permits a same-pass role removal — see
the final test and its note).

Run directly: python scripts/test_vi_retention_chain.py
"""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from phase1_support import GUILD, USER, execute, reset_database, rows

from utils import timed_ownership as t_own

VI_ROLE = 777001


def _seed_prestige_role(permanent_tier=3):
    execute("INSERT OR REPLACE INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)",
            (GUILD, 6, VI_ROLE))
    execute("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (GUILD,))
    execute("INSERT INTO levels (guild_id,user_id,xp,level,prestige) VALUES (?,?,0,1,?)",
            (GUILD, USER, permanent_tier))
    execute("INSERT INTO economy (guild_id,user_id,balance,diamonds) VALUES (?,?,0,0)",
            (GUILD, USER))


def _seed_retention_obligation():
    execute(
        "INSERT INTO timed_holdings (guild_id,user_id,item_name,item_type,"
        "quantity,expires_at,role_id,source) VALUES (?,?,?,?,1,?,?,?)",
        (GUILD, USER, "VI role retention", "role_retention",
         (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), VI_ROLE, "test"))


def _seed_vi_activation(activated_at):
    execute("DELETE FROM prestige_vi_activations WHERE guild_id=? AND user_id=?", (GUILD, USER))
    execute("INSERT INTO prestige_vi_activations (guild_id,user_id,activated_at) VALUES (?,?,?)",
            (GUILD, USER, activated_at.isoformat()))


def _role_obj():
    return SimpleNamespace(id=VI_ROLE)


def _guild(get_member_side_effect, fetch_member_side_effect=None):
    role = _role_obj()

    async def fetch_roles():
        return [role]

    server = SimpleNamespace(
        id=GUILD, owner_id=999,
        get_role=lambda rid: role if rid == VI_ROLE else None,
        fetch_roles=fetch_roles,
        get_member=get_member_side_effect,
        fetch_member=AsyncMock(
            side_effect=fetch_member_side_effect or LookupError("not found")),
    )
    return SimpleNamespace(get_guild=lambda gid: server if gid == GUILD else None)


def _member(premium_since, *, has_premium_attr=True, guild=None):
    ns = {"id": USER, "roles": [_role_obj()], "remove_roles": AsyncMock(), "guild": guild}
    if has_premium_attr:
        ns["premium_since"] = premium_since
    m = SimpleNamespace(**ns)
    if guild is not None:
        m.guild = guild
    return m


class VIRetentionChainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        _seed_prestige_role(permanent_tier=3)
        _seed_retention_obligation()

    async def test_genuinely_entitled_vi_member_is_preserved_not_removed(self):
        """Sanity/positive case: currently boosting + valid activation in this
        session -> the chain must recognize VI entitlement and leave the role
        and the obligation alone (no remove_roles call, obligation cleared as
        satisfied rather than destructively removed)."""
        now = datetime.now(timezone.utc)
        _seed_vi_activation(now - timedelta(hours=1))
        premium_since = now - timedelta(hours=2)
        bot = SimpleNamespace(get_guild=None)
        member = _member(premium_since)
        guild = _guild(get_member_side_effect=lambda uid: member if uid == USER else None)
        guild_obj = guild.get_guild(GUILD)
        member.guild = guild_obj
        bot.get_guild = guild.get_guild

        stats = await t_own.reconcile_role_retentions(bot=bot)

        self.assertEqual(stats["removed"], 0, stats)
        member.remove_roles.assert_not_called()
        self.assertEqual(
            len(rows("SELECT 1 FROM prestige_vi_activations WHERE guild_id=? AND user_id=?",
                     (GUILD, USER))),
            1, "a live VI activation must not be deleted while still entitled")
        self.assertEqual(
            len(rows("SELECT 1 FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=?",
                     (GUILD, USER, VI_ROLE))),
            0, "the obligation should be cleared as satisfied, not left dangling, once "
            "entitlement is confirmed")

    async def test_initial_member_resolution_failure_touches_nothing(self):
        """guild.get_member() misses, guild.fetch_member() raises a generic
        error (not NotFound/10007) -> the pass must KEEP the obligation,
        never call remove_roles, and never touch the VI activation row,
        since the member couldn't be resolved at all."""
        now = datetime.now(timezone.utc)
        _seed_vi_activation(now - timedelta(hours=1))
        bot = SimpleNamespace(get_guild=None)
        guild = _guild(get_member_side_effect=lambda uid: None,
                       fetch_member_side_effect=RuntimeError("Discord API 503"))
        bot.get_guild = guild.get_guild

        stats = await t_own.reconcile_role_retentions(bot=bot)

        self.assertEqual(stats["removed"], 0, stats)
        self.assertGreaterEqual(stats["kept"] + stats["failed"], 1, stats)
        self.assertEqual(
            len(rows("SELECT 1 FROM prestige_vi_activations WHERE guild_id=? AND user_id=?",
                     (GUILD, USER))),
            1, "activation must survive an unresolved member")
        self.assertEqual(
            len(rows("SELECT 1 FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=?",
                     (GUILD, USER, VI_ROLE))),
            1, "obligation must survive an unresolved member")

    async def test_uncertain_boost_status_preserves_the_activation_row(self):
        """Member resolves fine, but the per-member boost-status evidence
        itself is unreadable (simulates a Member snapshot where discord.py
        hasn't populated premium_since) -> _reconcile_vi_activation's own
        explicit uncertainty guard must fire and the activation row must
        NOT be deleted, whatever the role-removal decision above it does."""
        now = datetime.now(timezone.utc)
        _seed_vi_activation(now - timedelta(hours=1))
        bot = SimpleNamespace(get_guild=None)
        member = _member(None, has_premium_attr=False)
        guild = _guild(get_member_side_effect=lambda uid: member if uid == USER else None)
        guild_obj = guild.get_guild(GUILD)
        member.guild = guild_obj
        bot.get_guild = guild.get_guild

        stats = await t_own.reconcile_role_retentions(bot=bot)

        self.assertEqual(
            len(rows("SELECT 1 FROM prestige_vi_activations WHERE guild_id=? AND user_id=?",
                     (GUILD, USER))),
            1, "N1: uncertain boost-status evidence must never destroy the "
            "underlying VI activation row")
        self.assertEqual(stats["removed"], 0,
                         "N1: uncertain boost status must not be treated as "
                         f"confirmed non-entitlement and drive a role removal: {stats}")
        member.remove_roles.assert_not_called()
        self.assertEqual(
            len(rows("SELECT 1 FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=?",
                     (GUILD, USER, VI_ROLE))),
            1, "the retention obligation must be kept (re-asked later), not "
            "cleared, while entitlement is undetermined")

    async def test_confirmed_not_boosting_legitimately_expires_stale_activation(self):
        """Negative control: when the member is CONFIRMEDLY not boosting
        (premium_since is actually None, not just missing/unreadable) and
        the activation predates that confirmation, deleting the stale
        activation row is the correct, intended behaviour -- this must NOT
        be weakened by the N1 fix above, or real VI expiry would break."""
        now = datetime.now(timezone.utc)
        _seed_vi_activation(now - timedelta(days=2))
        bot = SimpleNamespace(get_guild=None)
        member = _member(None, has_premium_attr=True)  # confirmed: not boosting
        guild = _guild(get_member_side_effect=lambda uid: member if uid == USER else None)
        guild_obj = guild.get_guild(GUILD)
        member.guild = guild_obj
        bot.get_guild = guild.get_guild

        await t_own.reconcile_role_retentions(bot=bot)

        self.assertEqual(
            len(rows("SELECT 1 FROM prestige_vi_activations WHERE guild_id=? AND user_id=?",
                     (GUILD, USER))),
            0, "a confirmed-expired VI session's stale activation row should "
            "still be cleaned up")


if __name__ == "__main__":
    unittest.main()
