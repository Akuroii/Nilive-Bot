"""Booster entitlement policy: one ELIGIBLE / INELIGIBLE / UNKNOWN path.

Real cog + real ledger + real SQLite. Discord is a local double with
discord.py's *actual* shape: ``Member`` has ``premium_since`` and NO
per-member boost count, ``Guild`` has ``premium_subscriber_role`` /
``premium_subscription_count``, managed roles refuse assignment, and
``guild.audit_logs`` yields ``member_role_update`` entries whose
``before.roles`` / ``after.roles`` are the removed / added roles (discord.py's
``_handle_role`` mapping of ``$remove`` / ``$add``).

    python tests/test_booster_entitlement_policy.py        # exit 0 = all pass

Covers, per the remediation brief:
  * eligible + holds -> keep; eligible + missing -> grant/restore;
  * ineligible + holds -> remove (unless another entitlement owns it);
  * unknown + holds -> keep; unknown + missing -> never grant blindly;
  * legacy ``suppressed``/``retired`` rows are not a permanent opt-out;
  * ambiguous in-flight delivery is never re-sent blindly;
  * colour roles / Booster-only Reaction Roles (button AND select-menu
    option) are enforced but never auto-granted (their selection belongs to
    the member);
  * the native @Server Booster role is never mutated;
  * warnings only after a CONFIRMED restoration, never a duplicate, never an
    accusation, never fatal; restoration survives an unusable warning channel;
  * string-typed Dashboard configuration ids still work.
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update({
    "DATABASE_PATH": os.path.join(tempfile.mkdtemp(prefix="boost-policy-"), "s.db"),
    "NERO_ENVIRONMENT": "production", "OWNER_ID": "999999999",
    "SECRET_KEY": "f" * 48,
    "DISCORD_TOKEN": "M" * 24 + "." + "A" * 6 + "." + "B" * 27,
})

import aiosqlite  # noqa: E402
import discord  # noqa: E402

import database  # noqa: E402
from cogs import boost as boost_cog  # noqa: E402
from cogs.boost import Boost  # noqa: E402
from utils import boost_roles  # noqa: E402
from utils.boost_ledger import ensure_boost_ledger_tables  # noqa: E402

GUILD = 1413528046785101865
WARN_CHANNEL = 900000000000009001
ANNOUNCE = 900000000000009002
USER = 777000111
START = datetime.now(timezone.utc) - timedelta(days=2)

B1, B2 = 9101, 9102          # configured reward tiers
COLOUR = 9201                # self-picked colour role
REACTION = 9301              # Booster-only Reaction Role
NATIVE = 9001                # Discord's managed @Server Booster role


class Role:
    def __init__(self, rid, position=10, managed=False):
        self.id, self.name, self.position, self.managed = rid, str(rid), position, managed
        self.mention = f"<@&{rid}>"

    def is_assignable(self):
        return not self.managed


class Member:
    """discord.Member shape: premium_since only, never a boost count."""

    def __init__(self, guild, uid, since, roles):
        self.guild, self.id, self.premium_since = guild, uid, since
        self.roles = list(roles)
        self.added, self.removed = [], []
        self.mention, self.display_avatar, self.bot = f"<@{uid}>", None, False
        self.fail_add = None
        self.fail_remove = None

    async def add_roles(self, role, reason=None):
        if self.fail_add:
            raise self.fail_add
        self.added.append(role.id)
        if role not in self.roles:
            self.roles.append(role)

    async def remove_roles(self, role, reason=None):
        if self.fail_remove:
            raise self.fail_remove
        self.removed.append(role.id)
        if role in self.roles:
            self.roles.remove(role)

    def held(self):
        return {r.id for r in self.roles}


class Channel:
    def __init__(self, cid, send_ok=True):
        self.id, self.name, self.sent = cid, str(cid), []
        self._send_ok = send_ok

    async def send(self, **kwargs):
        if not self._send_ok:
            raise discord.HTTPException(NS(status=500, reason="boom"), "boom")
        self.sent.append(kwargs)

    def permissions_for(self, me):
        return NS(send_messages=True, view_channel=True, read_message_history=True)


class AuditIter:
    def __init__(self, entries=(), exc=None):
        self.entries, self.exc = list(entries), exc

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.exc:
            raise self.exc
        if not self.entries:
            raise StopAsyncIteration
        return self.entries.pop(0)


def audit_entry(target_id, role, *, user=None, age=5, before_has=True, after_has=False):
    return NS(
        target=NS(id=target_id), user=user,
        before=NS(roles=[role] if before_has else []),
        after=NS(roles=[role] if after_has else []),
        created_at=datetime.now(timezone.utc) - timedelta(seconds=age),
    )


class Guild:
    def __init__(self):
        self.id = GUILD
        self.name = "policy"
        self.premium_subscription_count = 14  # must never be read per member
        self.owner_id = 0
        self.chunked = True
        self.unavailable = False
        self.roles = {r.id: r for r in (
            Role(1, 100), Role(NATIVE, 5, managed=True), Role(B1), Role(B2),
            Role(COLOUR), Role(REACTION))}
        self.premium_subscriber_role = self.roles[NATIVE]
        self.me = NS(id=424242, top_role=self.roles[1],
                     guild_permissions=NS(manage_roles=True, administrator=False))
        self._members = {}
        self.channels = {WARN_CHANNEL: Channel(WARN_CHANNEL), ANNOUNCE: Channel(ANNOUNCE)}
        self.system_channel = SystemChannel()
        self.system_channel_id = ANNOUNCE
        self.audit = []
        self.audit_exc = None
        self.audit_calls = 0

    # -- Discord-ish accessors -------------------------------------------
    @property
    def members(self):
        return list(self._members.values())

    def get_member(self, uid):
        return self._members.get(int(uid))

    def get_role(self, rid):
        try:
            return self.roles.get(int(rid))
        except (TypeError, ValueError):
            return None

    def get_channel(self, cid):
        try:
            return self.channels.get(int(cid))
        except (TypeError, ValueError):
            return None

    async def fetch_member(self, uid):
        if self.down:
            raise TimeoutError("api down")
        member = self._members.get(int(uid))
        if member is None:
            raise discord.NotFound(NS(status=404, reason="Not Found"), "unknown member")
        return member

    def audit_logs(self, limit=50, action=None):
        self.audit_calls += 1
        return AuditIter(list(self.audit), exc=self.audit_exc)

    down = False


class SystemChannel(Channel):
    def __init__(self):
        super().__init__(ANNOUNCE)
        self.messages = []

    async def history(self, limit=100, after=None, oldest_first=True):
        for message in sorted(self.messages, key=lambda m: m.id):
            if after is None or message.id > getattr(after, "id", 0):
                yield message


class Bot:
    def __init__(self, guild):
        self.guilds = [guild]
        self.guild = guild

    def get_guild(self, gid):
        return self.guild if int(gid) == self.guild.id else None


async def sql(query, args=()):
    async with aiosqlite.connect(database.DB_PATH) as db:
        rows = await (await db.execute(query, args)).fetchall()
        await db.commit()
        return rows


class PolicyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await database.init_db()
        await ensure_boost_ledger_tables()
        for table in ("boost_config", "boost_color_roles", "member_boost_events",
                      "member_boost_scan_state", "member_boost_role_state",
                      "reaction_roles", "reaction_role_selects",
                      "reaction_role_select_options", "reaction_role_expiry",
                      "guild_settings_kv", "mvp_config", "twitch_config"):
            await sql(f"DELETE FROM {table}")
        boost_roles.reset_runtime_state()
        boost_cog._tamper_alerted.clear()
        await sql("INSERT INTO boost_config(guild_id,boost1_role_id,boost2_role_id,"
                  "enabled,auto_remove_on_unboost) VALUES(?,?,?,1,1)",
                  (GUILD, B1, B2))
        self.guild = Guild()
        self.guild.down = False
        self.cog = Boost(Bot(self.guild))

        async def noop(member):
            return None
        self.cog._reconcile_prestige = noop
        self.n = 0

    # -- helpers ---------------------------------------------------------
    def member(self, *roles, since=START, uid=USER):
        m = Member(self.guild, uid, since, [self.guild.roles[r] for r in roles])
        self.guild._members[uid] = m
        return m

    def boost_messages(self, m, count, at=None):
        at = at or m.premium_since
        for _ in range(count):
            self.n += 1
            when = at + timedelta(seconds=self.n)
            self.guild.system_channel.messages.append(NS(
                guild=self.guild, author=m, content="", created_at=when,
                id=discord.utils.time_snowflake(when) + self.n,
                type=discord.MessageType.premium_guild_subscription))

    async def catch_up_history(self):
        """Mark the scan as having read past the session start."""
        from utils.boost_ledger import _upsert_scan_state
        await _upsert_scan_state(GUILD, ANNOUNCE, 999999999999999999, "ok")

    async def scan(self):
        return await self.cog.reconcile_guild_boost_ledger(self.guild)

    async def update(self, m, held_before):
        before = NS(id=m.id, premium_since=m.premium_since,
                    roles=[self.guild.roles[r] for r in held_before])
        await self.cog.on_member_update(before, m)

    def status(self, rid, session=START, uid=USER):
        row = None
        for candidate in self._sync_rows(
                "SELECT status FROM member_boost_role_state WHERE guild_id=? AND "
                "user_id=? AND role_id=? AND session_premium_since=?",
                (GUILD, uid, rid, session.isoformat())):
            row = candidate[0]
        return row

    @staticmethod
    def _sync_rows(query, args=()):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(database.DB_PATH)) as db:
            rows = db.execute(query, args).fetchall()
            db.commit()
            return rows

    def warn_sends(self):
        return self.guild.channels[WARN_CHANNEL].sent

    def set_warn_channel(self, cid=WARN_CHANNEL):
        self._sync_rows("INSERT INTO guild_settings_kv(guild_id,key,value) VALUES(?,?,?)",
                        (GUILD, 'boost:warn_channel_id', str(cid)))
        return self.guild.channels.get(cid)

    # -- 1. eligible keeps what it holds ---------------------------------
    async def test_eligible_holder_is_never_mutated(self):
        m = self.member(B1, B2, COLOUR)
        self.boost_messages(m, 2)
        await self.scan()
        await self.scan()
        self.assertEqual((m.added, m.removed), ([], []))
        self.assertEqual(self.status(B2), 'delivered')

    # -- 2. eligible without the reward is granted ------------------------
    async def test_first_boost_delivers_tier_one_and_confirmed_tier_two(self):
        m = self.member()
        before = NS(id=m.id, premium_since=None, roles=[])
        await self.cog.on_member_update(before, m)
        self.assertEqual(m.held(), {B1})  # tier 2 needs positive evidence
        self.boost_messages(m, 1)
        await self.cog.on_message(self.guild.system_channel.messages[-1])
        self.assertNotIn(B2, m.held())
        self.boost_messages(m, 1)
        await self.cog.on_message(self.guild.system_channel.messages[-1])
        self.assertIn(B2, m.held())
        self.assertEqual(self.status(B1), 'delivered')
        self.assertEqual(self.status(B2), 'delivered')

    async def test_late_verified_evidence_grants_without_a_live_event(self):
        # Boosted twice while Nero was offline: the backfill is the evidence.
        m = self.member()
        self.boost_messages(m, 2)
        self.guild.system_channel.messages.reverse()
        self.guild.system_channel.messages.reverse()
        self.guild.channels[ANNOUNCE] = self.guild.system_channel
        await self.scan()
        await self.scan()
        self.assertEqual(m.held(), {B1, B2})

    # -- 3. documented delivery removed while offline is restored ---------
    async def test_offline_removal_of_a_documented_reward_is_restored(self):
        self.set_warn_channel()
        m = self.member()
        self.boost_messages(m, 1)
        await self.cog.on_message(self.guild.system_channel.messages[0])
        await self.scan()
        self.assertEqual(m.held(), {B1})
        m.added.clear()
        m.roles = []  # someone removed it while Nero was not listening
        await self.scan()
        self.assertIn(B1, m.held())
        self.assertEqual(m.added, [B1])
        self.assertEqual(self.status(B1), 'delivered')
        self.assertEqual(len(self.warn_sends()), 1)
        embed = self.warn_sends()[0]['embed']
        text = " ".join(str(f.value) for f in embed.fields)
        self.assertIn("periodic reconciliation", text)  # never a guessed actor

    async def test_suppressed_and_retired_legacy_rows_are_not_terminal(self):
        for status in ('suppressed', 'retired', 'unverified'):
            with self.subTest(status=status):
                self._sync_rows("DELETE FROM member_boost_role_state")
                await sql("INSERT INTO member_boost_role_state"
                          "(guild_id,user_id,role_id,session_premium_since,status,updated_at)"
                          " VALUES(?,?,?,?,?,CURRENT_TIMESTAMP)",
                          (GUILD, USER, B1, START.isoformat(), status))
                m = self.member()
                self.boost_messages(m, 1)
                await self.scan()
                self.assertIn(B1, m.held(), status)
                self.assertEqual(self.status(B1), 'delivered')

    # -- 4. live manual removal: restore once, warn once, confirmed --------
    async def test_live_manual_removal_restores_and_warns_once(self):
        self.set_warn_channel()
        moderator = NS(id=99, bot=False, mention="<@mod>")
        self.guild.audit = [audit_entry(USER, self.guild.roles[B2], user=moderator)]
        m = self.member(B1, B2)
        self.boost_messages(m, 2)
        await self.cog.on_message(self.guild.system_channel.messages[0])
        await self.scan()
        self.assertEqual(self.status(B2), 'delivered')
        m.roles = [self.guild.roles[B1]]  # admin strips Infinity Aura
        await self.update(m, [B1, B2])
        self.assertIn(B2, m.held())
        sends = self.warn_sends()
        self.assertEqual(len(sends), 1)
        text = " ".join(str(f.value) for f in sends[0]['embed'].fields)
        self.assertIn("<@mod>", text)
        self.assertIn("restored", text.lower())
        # A delayed duplicate of the same gateway event must not alert again.
        before = NS(id=m.id, premium_since=m.premium_since,
                    roles=[self.guild.roles[B1], self.guild.roles[B2]])
        await self.cog.on_member_update(before, m)
        self.assertEqual(len(self.warn_sends()), 1)

    async def test_removal_that_cannot_be_restored_produces_no_false_alert(self):
        self.set_warn_channel()
        self.guild.audit = [audit_entry(USER, self.guild.roles[B2],
                                        user=NS(id=99, bot=False, mention="<@mod>"))]
        m = self.member(B1, B2)
        self.boost_messages(m, 2)
        await self.cog.on_message(self.guild.system_channel.messages[0])
        await self.scan()
        m.roles = [self.guild.roles[B1]]
        m.fail_add = discord.Forbidden(NS(status=403, reason="Forbidden"), "nope")
        await self.update(m, [B1, B2])
        self.assertNotIn(B2, m.held())
        self.assertEqual(self.warn_sends(), [])  # never claim an unconfirmed restore
        self.assertIn(self.status(B2), ('delivered', 'pending'))  # obligation kept

    async def test_unusable_warning_channel_never_blocks_restoration(self):
        self.set_warn_channel(cid=123456789)  # not in cache: deleted channel
        m = self.member(B1, B2)
        self.boost_messages(m, 2)
        await self.cog.on_message(self.guild.system_channel.messages[0])
        await self.scan()
        m.roles = [self.guild.roles[B1]]
        await self.update(m, [B1, B2])
        self.assertIn(B2, m.held())

    async def test_audit_log_without_permission_still_restores_and_says_unknown(self):
        self.set_warn_channel()
        self.guild.audit_exc = discord.Forbidden(NS(status=403, reason="Forbidden"), "no log")
        m = self.member(B1, B2)
        self.boost_messages(m, 2)
        await self.cog.on_message(self.guild.system_channel.messages[0])
        await self.scan()
        m.roles = [self.guild.roles[B1]]
        await self.update(m, [B1, B2])
        self.assertIn(B2, m.held())
        text = " ".join(str(f.value) for f in self.warn_sends()[0]['embed'].fields)
        self.assertIn("unavailable", text)
        self.assertIn("Unknown", text)

    async def test_neros_own_removal_is_never_reported_as_tampering(self):
        self.set_warn_channel()
        moderator = NS(id=self.guild.me.id, bot=True, mention="<@nero>")
        self.guild.audit = [audit_entry(USER, self.guild.roles[B2], user=moderator)]
        m = self.member(B1, B2)
        self.boost_messages(m, 2)
        await self.cog.on_message(self.guild.system_channel.messages[0])
        await self.scan()
        # Discord also shows Nero's own removal in the Audit Log: the member
        # unboosts, so Nero retires the role. No warning may be raised.
        ended = Member(self.guild, USER, None, list(m.roles))
        self.guild._members[USER] = ended
        await self.cog.on_member_update(m, ended)
        self.assertEqual(self.warn_sends(), [])

    async def test_ineligible_removal_is_enforced_without_a_warning(self):
        self.set_warn_channel()
        await sql("INSERT INTO boost_color_roles(guild_id,role_id,role_name,"
                  "requires_boost_level) VALUES(?,?,?,1)", (GUILD, COLOUR, 'Blue'))
        await sql("INSERT INTO reaction_roles(guild_id,channel_id,message_id,role_id,"
                  "booster_only) VALUES(?,1,2,?,1)", (GUILD, REACTION))
        m = self.member(B1, B2, COLOUR, REACTION, since=None)
        await self.scan()
        self.assertEqual(m.held(), set())
        self.assertEqual(self.warn_sends(), [])

    # -- 5. unknown never guesses ----------------------------------------
    async def test_unknown_holds_what_it_has_and_grants_nothing(self):
        m = self.member(B2, COLOUR)  # no ledger evidence at all
        await self.scan()
        await self.update(m, [B2, COLOUR])
        # Tier 1 is proven by premium_since; the tier-2 colour/role is kept
        # but never re-derived or removed without evidence.
        self.assertEqual(m.held(), {B1, B2, COLOUR})
        self.assertEqual(m.removed, [])
        self.assertEqual(m.added, [B1])  # only the proven tier-1 reward
        other = self.member(since=START, uid=USER + 1)
        await self.scan()
        self.assertEqual(other.held(), {B1})  # tier 1 is never "unknown"
        self.assertNotIn(B2, other.added)

    async def test_member_fetch_failure_is_unknown_and_mutates_nothing(self):
        m = self.member(B1, since=None)
        self.guild.down = True
        for _ in range(3):
            await self.scan()
        self.assertEqual(m.removed, [])
        self.guild.down = False
        boost_roles._backoff.clear()
        await self.scan()
        self.assertEqual(m.held(), set())

    async def test_in_flight_claim_is_never_resent_blindly(self):
        m = self.member()
        self.boost_messages(m, 1)
        await self.cog._sync_rewards(self.guild, m, START.isoformat(), new_session=True,
                                     deliver=False)
        await sql("UPDATE member_boost_role_state SET status='in_flight'")
        m.added.clear()
        await self.scan()
        await self.scan()
        self.assertEqual(m.added, [])
        self.assertEqual(self.status(B1), 'in_flight')
        # ...but it can never strand the reward: past the settle window the
        # claim is retried exactly once (add_roles is idempotent, so a resend
        # cannot duplicate a role), then settled as delivered.
        stale = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        await sql("UPDATE member_boost_role_state SET updated_at=?", (stale,))
        await self.scan()
        self.assertEqual(m.added, [B1])
        self.assertEqual(self.status(B1), 'delivered')
        await self.scan()
        self.assertEqual(m.added, [B1])  # never re-sent once settled

    # -- 6. self-service roles: enforce, never auto-grant ------------------
    async def test_colour_role_is_removed_when_ineligible_but_never_regranted(self):
        await sql("INSERT INTO boost_color_roles(guild_id,role_id,role_name,"
                  "requires_boost_level) VALUES(?,?,?,1)", (GUILD, COLOUR, 'Blue'))
        m = self.member(B1, COLOUR, since=None)
        await self.scan()
        self.assertNotIn(COLOUR, m.held())
        self.assertNotIn(COLOUR, m.added)
        # A member who deselects their own colour keeps it off.
        eligible = self.member(B1, COLOUR)
        self.boost_messages(eligible, 1)
        await self.scan()
        self.assertEqual(eligible.held(), {B1, COLOUR})
        eligible.roles = [self.guild.roles[B1]]
        await self.update(eligible, [B1, COLOUR])
        self.assertNotIn(COLOUR, eligible.held())
        self.assertEqual(eligible.added, [])

    async def test_booster_only_reaction_role_is_enforced_for_non_boosters(self):
        await sql("INSERT INTO reaction_roles(guild_id,channel_id,message_id,role_id,"
                  "booster_only) VALUES(?,1,2,?,1)", (GUILD, REACTION))
        m = self.member(REACTION, since=None)
        await self.scan()  # offline/missed unboost: no gateway event happened
        self.assertNotIn(REACTION, m.held())

    async def test_booster_only_reaction_role_is_kept_for_boosters(self):
        await sql("INSERT INTO reaction_roles(guild_id,channel_id,message_id,role_id,"
                  "booster_only) VALUES(?,1,2,?,1)", (GUILD, REACTION))
        m = self.member(B1, REACTION)
        self.boost_messages(m, 1)
        await self.scan()
        self.assertIn(REACTION, m.held())

    async def test_role_that_is_both_tier2_reward_and_level1_colour_is_kept(self):
        # The SAME role id is configured as the tier-2 reward and as a level-1
        # colour. A 1-boost member holding it must never lose it: the lowest
        # requirement across every Booster slot decides.
        await sql("INSERT INTO boost_color_roles(guild_id,role_id,role_name,"
                  "requires_boost_level) VALUES(?,?,?,1)", (GUILD, B2, 'Blue'))
        m = self.member(B2)
        self.boost_messages(m, 1)
        await self.scan()
        self.assertIn(B2, m.held())
        self.assertEqual(m.removed, [])
        # A full unboost still retires it (no requirement is satisfied).
        ended = Member(self.guild, USER, None, list(m.roles))
        self.guild._members[USER] = ended
        await self.cog.on_member_update(m, ended)
        self.assertNotIn(B2, ended.held())

    async def test_select_menu_booster_role_is_enforced_for_non_boosters(self):
        # A Booster-only SELECT OPTION is a different table from the button
        # panel (reaction_role_select_options, joined through its select).
        await sql("INSERT INTO reaction_role_selects(guild_id,channel_id,message_id,"
                  "custom_id) VALUES(?,1,2,'sel')", (GUILD,))
        select_id = (await sql("SELECT id FROM reaction_role_selects"))[0][0]
        await sql("INSERT INTO reaction_role_select_options(select_id,message_id,role_id,"
                  "label,booster_only) VALUES(?,2,?,'Aura',1)", (select_id, REACTION))
        m = self.member(REACTION, since=None)
        await self.scan()
        self.assertNotIn(REACTION, m.held())
        # A booster keeps it, and it is never auto-granted back.
        booster = self.member(REACTION)
        self.boost_messages(booster, 1)
        await self.scan()
        self.assertIn(REACTION, booster.held())
        self.assertNotIn(REACTION, booster.added)

    # -- 7. shared / independent entitlements ------------------------------
    async def test_independent_entitlement_survives_booster_removal(self):
        m = self.member(B1, since=None)
        await sql("INSERT INTO reaction_roles(guild_id,channel_id,message_id,role_id,"
                  "booster_only) VALUES(?,1,2,?,0)", (GUILD, B1))
        await sql("INSERT INTO reaction_role_expiry(guild_id,user_id,role_id,message_id,"
                  "expires_at) VALUES(?,?,?,2,'2099-01-01T00:00:00+00:00')", (GUILD, USER, B1))
        await self.scan()
        await self.scan()
        self.assertIn(B1, m.held())

    async def test_native_booster_role_is_never_mutated(self):
        await sql("UPDATE boost_config SET boost1_role_id=?, boost2_role_id=?",
                  (NATIVE, NATIVE))
        m = self.member(NATIVE)
        self.boost_messages(m, 1)
        await self.scan()
        ended = Member(self.guild, USER, None, list(m.roles))
        self.guild._members[USER] = ended
        await self.cog.on_member_update(m, ended)
        self.assertEqual(ended.removed, [])
        self.assertEqual(m.added, [])

    # -- 8. configuration typing ------------------------------------------
    async def test_dashboard_string_role_ids_are_honoured(self):
        # The Dashboard picker writes TEXT ids; /boost_setup writes integers.
        await sql("UPDATE boost_config SET boost1_role_id=?, boost2_role_id=?",
                  (str(B1), str(B2)))
        self.set_warn_channel()
        moderator = NS(id=99, bot=False, mention="<@mod>")
        self.guild.audit = [audit_entry(USER, self.guild.roles[B2], user=moderator)]
        m = self.member(B1, B2)
        self.boost_messages(m, 2)
        await self.cog.on_message(self.guild.system_channel.messages[0])
        await self.scan()
        m.roles = [self.guild.roles[B1]]
        await self.update(m, [B1, B2])
        self.assertIn(B2, m.held())                # tamper detection works
        self.assertEqual(len(self.warn_sends()), 1)
        # ...and an offline full unboost still retires the documented reward.
        ended = Member(self.guild, USER, None, list(m.roles))
        self.guild._members[USER] = ended
        await self.scan()
        self.assertEqual(ended.held(), set())

    # -- 9. bounded restoration -------------------------------------------
    async def test_repeated_removal_is_restored_once_per_backoff_window(self):
        m = self.member()
        self.boost_messages(m, 1)
        await self.scan()
        self.assertEqual(m.held(), {B1})
        m.added.clear()
        for _ in range(3):  # Discord removes it again right after each pass
            m.roles = []
            await self.scan()
        self.assertEqual(len(m.added), 1)  # spaced, not a 45s fight loop
        boost_roles.reset_runtime_state()  # the backoff has elapsed
        m.roles = []
        await self.scan()
        self.assertEqual(len(m.added), 2)

    async def test_missing_reward_role_without_any_record_is_a_first_grant(self):
        # No warning for a first grant: nothing had been delivered to restore.
        self.set_warn_channel()
        m = self.member()
        self.boost_messages(m, 1)
        await self.scan()
        self.assertEqual(m.held(), {B1})
        self.assertEqual(self.warn_sends(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
