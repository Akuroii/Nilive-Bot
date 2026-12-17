"""2nd-tier Booster ("Infinity Aura") role retention across a boost session
boundary: Boost._handle_new_boost() / _retire_stale_session_holdovers() /
retire_locked(grandfather_unknown=...) end to end.

ROOT CAUSE THIS FILE REGRESSION-TESTS
Discord cannot emit a silent "2 boosts -> 1 boost" event within one
continuous session (no per-member boost count is ever exposed), but a member
who fully un-boosts and then re-boosts with FEWER boosts gets a brand-new,
lower `premium_since` -- a real, event-driven session change. Before this
fix, `_handle_new_boost()` was purely additive: it granted whatever the new
session was eligible for, but never re-evaluated a reward/colour role the
member already held from the PRIOR session. Combined with `retire_locked()`'s
ledger-unknown gate defaulting to "keep" (correct mid-session, where a
missing boost message is genuinely ambiguous) applying unconditionally even
across a session boundary (where nothing should be grandfathered), the
2nd-tier role was never stripped from a member who dropped from 2 boosts to 1
this way -- it would be held forever.

SCOPE / HONEST LIMITS
- Discord is a local double. This is NOT live-gateway verification.
- This file does not re-test the existing, separately-verified behavior that
  a Discord-managed/native role (is_discord_managed_role) is never
  granted/removed by Nero -- see tests/test_boost_delivery.py::
  test_managed_and_native_roles_never_mutated_and_warnings_deduplicated,
  which already covers that for both configured tiers and continues to pass
  unmodified by this fix.
- This file does not re-test the pre-existing "manual same-session removal is
  suppressed, not restored" protection -- see
  tests/test_boost_delivery.py::test_admin_removal_suppresses_both_tiers_*,
  also unmodified and still passing.

Read-only: scratch DB, no Discord network, no live role changes.

    python tests/test_boost_tier2_session_boundary.py      # exit 0 = all pass
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import traceback

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

os.environ.update({
    "DATABASE_PATH": os.path.join(tempfile.mkdtemp(prefix="boost-t2-"), "s.db"),
    "NERO_ENVIRONMENT": "production",
    "OWNER_ID": "704453350384730237",
    "SECRET_KEY": "f" * 48,
    "DISCORD_TOKEN": "M" * 24 + "." + "A" * 6 + "." + "B" * 27,
})

GUILD = 1413528046785101865
USER = 555555555555555555
BOOST1_ROLE = 900000000000000001   # tier 1; modeled as Discord's native,
                                    # integration-managed Server Booster role
BOOST2_ROLE = 900000000000000002   # tier 2 ("Infinity Aura"), Nero-managed
ANNOUNCE = 900000000000000010

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))
    return ok


class _Role:
    def __init__(self, rid, name="Role", position=10, managed=False):
        self.id, self.name, self.position, self.managed = rid, name, position, managed

    def is_assignable(self):
        return not self.managed


class _Member:
    def __init__(self, mid, premium_since=None, roles=None, guild=None):
        self.id = mid
        self.guild = guild
        self.premium_since = premium_since
        self.roles = list(roles or [])
        self.mention = f"<@{mid}>"
        self.display_avatar = None
        self.added: list[int] = []
        self.removed: list[int] = []

    async def add_roles(self, role, reason=None):
        if role not in self.roles:
            self.roles.append(role)
        self.added.append(role.id)

    async def remove_roles(self, role, reason=None):
        if role in self.roles:
            self.roles.remove(role)
        self.removed.append(role.id)


class _Channel:
    def __init__(self):
        self.id = ANNOUNCE
        self.sent = []

    async def send(self, **kw):
        self.sent.append(kw)


class _Guild:
    def __init__(self, member, role1, role2):
        self.id = GUILD
        self.name = "Scratch"
        self.premium_subscription_count = 14
        self.roles = [_Role(1, "bot", 100), role1, role2]
        self.me = type("Me", (), {
            "top_role": self.roles[0],
            "guild_permissions": type("P", (), {"administrator": False, "manage_roles": True})(),
        })()
        self.members = {member.id: member}
        self._channel = _Channel()
        self.owner_id = 0

    def get_role(self, rid):
        return next((r for r in self.roles if r.id == rid), None)

    def get_member(self, mid):
        return self.members.get(mid)

    def get_channel(self, cid):
        return self._channel if cid == ANNOUNCE else None

    async def fetch_member(self, mid):
        if mid in self.members:
            return self.members[mid]
        raise LookupError(mid)


class _Bot:
    def __init__(self):
        self.guilds: list[_Guild] = []

    def get_guild(self, gid):
        return self.guilds[0] if self.guilds else None

    def is_ready(self):
        return True


async def seed_config(enabled=1):
    import aiosqlite
    async with aiosqlite.connect(os.environ["DATABASE_PATH"]) as db:
        await db.execute("""
            INSERT INTO boost_config
                (guild_id, boost1_role_id, boost2_role_id, boost2_channel_id,
                 enabled, auto_remove_on_unboost)
            VALUES (?, ?, ?, ?, ?, 1)
        """, (GUILD, BOOST1_ROLE, BOOST2_ROLE, ANNOUNCE, enabled))
        await db.commit()


async def seed_tier2_evidence(uid, session, n, start):
    import aiosqlite
    async with aiosqlite.connect(os.environ["DATABASE_PATH"]) as db:
        for i in range(n):
            await db.execute("""
                INSERT INTO member_boost_events
                    (guild_id, user_id, message_id, boost_delta,
                     session_premium_since, created_at)
                VALUES (?,?,?,?,?,?)
            """, (GUILD, uid, start + i, 1, session, session))
        await db.commit()


async def main() -> int:
    import database
    await database.init_db()
    from cogs.boost import Boost
    from utils.boost_ledger import ensure_boost_ledger_tables
    await ensure_boost_ledger_tables()

    bot = _Bot()
    cog = Boost(bot)

    async def _noop(member):
        return None
    cog._reconcile_prestige = _noop

    await seed_config(enabled=1)
    old_session = "2024-05-01T00:00:00+00:00"
    new_session = "2024-06-01T00:00:00+00:00"

    # =========================================================================
    # Scenarios 1 & 3: both tiers active and stable; manual same-session
    # removal is suppressed (pre-existing protection), as a sanity baseline
    # before exercising the session-boundary fix itself.
    # =========================================================================
    role1 = _Role(BOOST1_ROLE, "Server Booster", 10, managed=True)
    role2 = _Role(BOOST2_ROLE, "Infinity Aura", 11)
    m1 = _Member(USER, premium_since=old_session, roles=[role1, role2])
    g1 = _Guild(m1, role1, role2)
    bot.guilds = [g1]
    await seed_tier2_evidence(USER, old_session, n=2, start=1000)

    before1 = _Member(USER, premium_since=old_session, roles=[role1, role2], guild=g1)
    after1 = _Member(USER, premium_since=old_session, roles=[role1, role2], guild=g1)
    g1.members[USER] = after1
    await cog.on_member_update(before1, after1)
    check("scenario 1: both tiers retained across a no-op update",
          not after1.added and not after1.removed,
          f"added={after1.added} removed={after1.removed}")

    role1b = _Role(BOOST1_ROLE, "Server Booster", 10, managed=True)
    role2b = _Role(BOOST2_ROLE, "Infinity Aura", 11)
    m3 = _Member(USER + 1, premium_since=old_session, roles=[])
    g3 = _Guild(m3, role1b, role2b)
    bot.guilds = [g3]
    m3.roles = [role1b]
    await seed_tier2_evidence(m3.id, old_session, n=2, start=1100)
    before3 = _Member(m3.id, premium_since=old_session, roles=[role1b, role2b], guild=g3)
    after3 = _Member(m3.id, premium_since=old_session, roles=[role1b], guild=g3)  # role2 vanished
    g3.members[m3.id] = after3
    await cog.on_member_update(before3, after3)
    # POLICY CHANGE (was: "not auto-restored ... pre-existing protection").
    # The old rule treated any removal seen in a live event as a permanent
    # opt-out, which is the production Infinity Aura bug: an admin removes a
    # documented reward from a member who still has 2+ boosts and the member
    # never gets it back. Removal is now an observation, not a verdict: the
    # ledger documents the delivery and the session still qualifies, so the
    # reward is restored (and the admin is warned about the removal).
    check("scenario 3 (policy change): a manually-removed tier-2 role IS "
          "restored within the same session when the delivery is documented",
          BOOST2_ROLE in after3.added, f"added={after3.added}")

    # =========================================================================
    # Scenario 2 / 4 core: the actual bug. A member holding tier-2 fully
    # un-boosts and immediately re-boosts with only ONE boost. Discord assigns
    # a brand-new premium_since (new session). No ledger evidence exists yet
    # for the new session -- the held-over tier-2 role must be retired, and
    # the native tier-1 role must never be touched by Nero at any point.
    # =========================================================================
    role1c = _Role(BOOST1_ROLE, "Server Booster", 10, managed=True)
    role2c = _Role(BOOST2_ROLE, "Infinity Aura", 11)
    m2 = _Member(USER + 2, premium_since=None, roles=[])
    g2 = _Guild(m2, role1c, role2c)
    bot.guilds = [g2]

    # Step 1: member boosts (session 1). Discord grants the native role
    # itself -- modeled directly, since that is Discord's job, not Nero's.
    before2a = _Member(m2.id, premium_since=None, roles=[], guild=g2)
    after2a = _Member(m2.id, premium_since=old_session, roles=[role1c], guild=g2)
    g2.members[m2.id] = after2a
    await cog.on_member_update(before2a, after2a)
    check("setup: tier-2 not granted yet (2nd boost unconfirmed)",
          BOOST2_ROLE not in after2a.added, f"added={after2a.added}")

    # Step 2: ledger evidence for session 1 arrives (2 boost system messages),
    # confirming level 2. In production this is driven by Boost.on_message()
    # recording the boost message and calling _sync_rewards() directly --
    # NOT by on_member_update, which never re-checks level on fresh evidence
    # alone. We invoke _sync_rewards the same way on_message does.
    await seed_tier2_evidence(m2.id, old_session, n=2, start=2000)
    after2b = _Member(m2.id, premium_since=old_session, roles=[role1c], guild=g2)
    g2.members[m2.id] = after2b
    await cog._sync_rewards(g2, after2b, old_session)
    check("setup: tier-2 genuinely granted through the real delivery pipeline",
          BOOST2_ROLE in after2b.added, f"added={after2b.added}")

    held = [role1c, role2c] if BOOST2_ROLE in after2b.added else [role1c]

    # Step 3: full unboost + immediate re-boost with one slot -> new, lower
    # session with no evidence yet.
    # One boost message for the new session plus a caught-up history scan is
    # what proves the lower tier; no evidence at all would be UNKNOWN.
    from utils.boost_ledger import _upsert_scan_state
    g2.system_channel_id = ANNOUNCE
    await seed_tier2_evidence(m2.id, new_session, n=1, start=3000)
    await _upsert_scan_state(GUILD, ANNOUNCE, 1, "ok")
    before2c = _Member(m2.id, premium_since=old_session, roles=held, guild=g2)
    after2c = _Member(m2.id, premium_since=new_session, roles=held, guild=g2)
    g2.members[m2.id] = after2c
    await cog.on_member_update(before2c, after2c)

    check("scenario 2/4: no extra grant on the new (lower) session",
          not after2c.added, f"added={after2c.added}")
    check("scenario 2/4 (THE BUG): tier-2 role is retired because the new "
          "session does not confirm 2+ boosts",
          BOOST2_ROLE in after2c.removed, f"removed={after2c.removed}")
    check("scenario 2/4: the native tier-1 role is NEVER added or removed by Nero",
          BOOST1_ROLE not in after2c.added and BOOST1_ROLE not in after2c.removed,
          f"added={after2c.added} removed={after2c.removed}")

    # =========================================================================
    # Scenario 4 (restart/duplicate-event safety): a second pass over the
    # same transition (e.g. a delayed/duplicate gateway event, or the
    # periodic reconciliation loop) must not resurrect the retired role.
    # =========================================================================
    after2c.added.clear()
    after2c.removed.clear()
    repeat_before = _Member(m2.id, premium_since=new_session, roles=list(after2c.roles), guild=g2)
    repeat_after = _Member(m2.id, premium_since=new_session, roles=list(after2c.roles), guild=g2)
    g2.members[m2.id] = repeat_after
    await cog.on_member_update(repeat_before, repeat_after)
    check("scenario 4: a repeated/delayed event for the same new session "
          "does not re-grant the retired tier-2 role",
          BOOST2_ROLE not in repeat_after.added, f"added={repeat_after.added}")

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n===== {passed}/{len(results)} checks passed =====")
    for n, ok, d in results:
        if not ok:
            print(f"  FAILED: {n} :: {d}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        sys.exit(2)
