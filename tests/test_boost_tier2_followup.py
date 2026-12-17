"""Regressions for the PR #184 review findings F1-F3 (Discord is a local double).

    python tests/test_boost_tier2_followup.py      # exit 0 = all pass
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_boost_tier2_session_boundary as T  # scratch env and doubles

OLD, NEW = "2024-05-01T00:00:00+00:00", "2024-06-01T00:00:00+00:00"


class Forbidden(Exception):
    status = 403


class Unavailable(Exception):
    status = 503


class Members(dict):
    """guild.members must iterate Members (the scan walks it), not IDs."""
    def __iter__(self):
        return iter(list(self.values()))


class Channel:
    """Readable system channel with no extra history, so real scans end 'ok'."""
    id = T.ANNOUNCE

    async def history(self, **kw):
        for message in ():
            yield message

    async def send(self, **kw):
        pass


async def lower_tier_evidence(guild, uid):
    """One boost message plus a caught-up scan proves the new session is tier 1."""
    from utils.boost_ledger import _upsert_scan_state
    await T.seed_tier2_evidence(uid, NEW, 1, uid * 10 + 3)
    await _upsert_scan_state(T.GUILD, T.ANNOUNCE, 1, "ok")


async def main():
    import aiosqlite
    import database
    await database.init_db()
    from cogs.boost import Boost
    from utils import boost_roles
    from utils.boost_ledger import ensure_boost_ledger_tables
    await ensure_boost_ledger_tables()
    await T.seed_config()
    bot = T._Bot()
    cog = Boost(bot)

    async def noop(member):
        pass
    cog._reconcile_prestige = noop

    async def state(uid):
        async with aiosqlite.connect(os.environ["DATABASE_PATH"]) as db:
            return await (await db.execute(
                "SELECT status FROM member_boost_role_state WHERE user_id=? AND role_id=? "
                "AND session_premium_since=?", (uid, T.BOOST2_ROLE, NEW))).fetchone()

    async def setup(uid):
        native = T._Role(T.BOOST1_ROLE, "Server Booster", 10, True)
        aura = T._Role(T.BOOST2_ROLE, "Infinity Aura", 11)
        old = T._Member(uid, OLD, [native])
        guild = T._Guild(old, native, aura)
        guild.members = Members(guild.members)
        guild.system_channel, guild.system_channel_id = Channel(), T.ANNOUNCE
        bot.guilds = [guild]
        await T.seed_tier2_evidence(uid, OLD, 2, uid * 10)
        await cog._sync_rewards(guild, old, OLD, new_session=True)
        assert aura in old.roles, "setup failed"
        new = T._Member(uid, NEW, old.roles, guild)
        guild.members[uid] = new
        return guild, old, new

    def has(m):
        return any(r.id == T.BOOST2_ROLE for r in m.roles)

    def clean(m):
        return T.BOOST1_ROLE not in m.added + m.removed

    async def echo(guild, m):
        before = T._Member(m.id, NEW, list(m.roles) + [guild.get_role(T.BOOST2_ROLE)], guild)
        await cog.on_member_update(before, m)

    async def evidence(guild, m):
        await T.seed_tier2_evidence(m.id, NEW, 1, m.id * 10 + 7)
        await cog._sync_rewards(guild, m, NEW)
        await cog.reconcile_guild_boost_ledger(guild)

    # F1: late evidence, with the gateway echo of Nero's own removal
    g, old, new = await setup(2001)
    await lower_tier_evidence(g, 2001)
    await cog.on_member_update(old, new)
    await echo(g, new)
    T.check("F1 echo is not suppression", await state(2001) == ("retired",), str(await state(2001)))
    await evidence(g, new)
    T.check("F1 late evidence restores Aura", has(new) and clean(new))
    await cog.on_member_update(old, new)
    T.check("F1 delayed event keeps Aura", has(new))
    before = T._Member(2001, NEW, list(new.roles), g)
    new.roles = [r for r in new.roles if r.id != T.BOOST2_ROLE]
    await cog.on_member_update(before, new)
    await cog.reconcile_guild_boost_ledger(g)
    # A confirmed-delivered Aura stripped by someone other than Nero, from a
    # still-eligible member (2001 has confirmed tier-2 evidence), must be
    # restored -- not left suppressed forever. See the production bug this
    # supersedes the old suppress-forever behavior for.
    T.check("genuine manual removal of a delivered role is restored",
            has(new) and await state(2001) == ("delivered",))

    # F2: other sync paths run first
    g, old, new = await setup(2002)
    await lower_tier_evidence(g, 2002)
    await cog._sync_rewards(g, new, NEW)
    T.check("F2 message sync first removes stale Aura", not has(new) and clean(new))
    await cog.on_member_update(old, new)
    await cog.reconcile_guild_boost_ledger(g)
    T.check("F2 repeated events do not resurrect", not has(new))

    g, old, new = await setup(2003)
    await lower_tier_evidence(g, 2003)
    await Boost(bot).reconcile_guild_boost_ledger(g)  # restarted bot, no member update
    T.check("F2 offline re-boost removed by scan", not has(new) and clean(new))

    g, old, new = await setup(2004)
    await lower_tier_evidence(g, 2004)
    async with aiosqlite.connect(os.environ["DATABASE_PATH"]) as db:
        from utils.boost_roles import observe
        await observe(db, g, 2004, NEW)  # the ledger's message path
        await db.commit()
    T.check("F2 bare observe() records no delivery", await state(2004) is None)

    # F3: failures, then retry
    for uid, kind in ((2005, "fetch"), (2006, "403"), (2007, "503"), (2008, "503 unverifiable")):
        g, old, new = await setup(uid)
        await lower_tier_evidence(g, uid)
        fetch, remove = g.fetch_member, new.remove_roles

        async def down(i):
            raise Unavailable()

        async def fail(role, reason=None, kind=kind):
            if kind == "503 unverifiable":
                g.fetch_member = down
            raise (Forbidden() if kind == "403" else Unavailable())

        if kind == "fetch":
            g.fetch_member = down
        else:
            new.remove_roles = fail
        await cog.on_member_update(old, new)
        for _ in range(3):
            g.fetch_member = down if kind == "fetch" else fetch
            await cog._sync_rewards(g, new, NEW)
        row = await state(uid)
        T.check(f"F3 {kind}: no false delivery", has(new) and row != ("delivered",), str(row))
        g.fetch_member, new.remove_roles = fetch, remove
        boost_roles._backoff.clear()  # the retry delay has elapsed
        await cog.reconcile_guild_boost_ledger(g)
        T.check(f"F3 {kind}: retry retires", not has(new) and await state(uid) == ("retired",))

    # F3: a failed removal must not block retirement on a later full unboost
    g, old, new = await setup(2009)
    await lower_tier_evidence(g, 2009)
    remove = new.remove_roles

    async def forbidden(role, reason=None):
        raise Forbidden()
    new.remove_roles = forbidden
    await cog.on_member_update(old, new)
    new.remove_roles = remove
    gone = T._Member(2009, None, new.roles, g)
    g.members[2009] = gone
    await cog.on_member_update(new, gone)
    T.check("failed retirement then unboost removes Aura", not has(gone))

    # F3: evidence arriving while removal is failing keeps the valid role
    g, old, new = await setup(2010)
    await lower_tier_evidence(g, 2010)
    new.remove_roles = forbidden
    await cog.on_member_update(old, new)
    await evidence(g, new)
    T.check("valid Aura kept after failed removal", has(new) and await state(2010) == ("delivered",))

    failed = [n for n, ok, _ in T.results if not ok]
    print(f"===== {len(T.results) - len(failed)}/{len(T.results)} checks passed =====")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
