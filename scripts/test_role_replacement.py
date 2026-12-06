"""Role Replacement — runtime regression harness (scratch database, Discord fakes).

What is pinned here:

  * both replacement directions: A arrives while B is worn, B arrives while A is
    worn (removing only the newly conflicting role);
  * A and B arriving in the SAME update: A wins, B is removed;
  * unrelated roles are never removed;
  * a removal-only event does nothing (no cascade from a removed role);
  * duplicate / repeated events are idempotent;
  * saving or editing a rule never scans members (no retroactive cleanup);
  * configuration validation: self-conflict, duplicate conflicts, a second rule
    for the same keep role, and directed cycles are refused;
  * ownership protection: a fulfilled Level claim, an equipped Shop item, a live
    timed holding, a timed reaction role, and a reaction-panel requirement all
    keep the conflicting role;
  * a role that is another rule's keep role is protected by ordering, not by luck;
  * Discord permission / hierarchy refusal and an unconfirmed removal are never
    reported as success: they create a retry row, and the retry loop resolves it;
  * runtime visibility: a rule saved through the DB is honoured by the very next
    member update with no restart and no cache step.

Run from the repository root:
    python scripts/test_role_replacement.py
The exit code is the harness's own (0 only when every check passed).
"""
import asyncio
import contextlib
import inspect
import io
import discord
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from phase1_support import (GUILD, USER, DB_FILE, execute, reset_database,  # noqa: E402
                               rows)

from utils import role_replacement as RR  # noqa: E402

BOT_ROLE = 900
ROLE_POSITIONS = (
    (BOT_ROLE, 50),        # the bot's own top role
    (4101, 10), (4102, 9), (4103, 8), (4104, 7),
    (4111, 6), (4112, 5),
    (7101, 4), (7102, 3), (7103, 2), (7104, 1),
)

KEEP = 4101
CONFLICT_B = 4102
CONFLICT_C = 4103
UNRELATED = 4104
KEEP2 = 4111
CONFLICT_D = 4112
FAILS = []


def check(label, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(label)


class Role:
    """Discord role double: identity is the id, order is the POSITION.

    discord.Role compares by position, never by id; the hierarchy guard depends
    on that, so the double must behave the same or the guard goes untested.
    """
    __hash__ = object.__hash__

    def __init__(self, role_id, position=5, managed=False, default=False,
                 guild=None):
        self.id = int(role_id)
        self.name = f"role-{role_id}"
        self.position = position
        self.managed = managed
        self._default = default
        self._guild = guild

    def is_default(self):
        return self._default

    def is_assignable(self):
        """Same contract as discord.Role: @everyone, managed, and anything at or
        above the bot's own top role cannot be assigned."""
        if self._default or self.managed:
            return False
        top = getattr(getattr(self._guild, "me", None), "top_role", None)
        if top is not None:
            return top.position > self.position
        return True

    def __eq__(self, other):
        return isinstance(other, Role) and other.id == self.id

    def __lt__(self, other):
        return self.position < other.position

    def __gt__(self, other):
        return self.position > other.position

    def __ge__(self, other):
        return self.position >= other.position

    def __le__(self, other):
        return self.position <= other.position


class _NotFound(discord.NotFound):
    """A real discord.NotFound: the member is confirmed absent from the guild."""

    def __init__(self):
        Exception.__init__(self, "Unknown Member")


class Member:
    """A member whose Discord calls can fail, or can return without effect."""

    def __init__(self, guild, user_id=USER, roles=(), *, fail_remove=False,
                 lie_remove=False):
        self.id = int(user_id)
        self.guild = guild
        self.bot = False
        self.premium_since = None
        self.fail_remove = fail_remove
        self.lie_remove = lie_remove
        # Runs on the first authoritative read a removal makes; lets a test
        # stage "another operation acted just before the read".
        self.on_fetch = None
        self.fetch_count = 0
        self.remove_calls = []
        self.roles = [guild.roles[r] for r in roles]
        self.top_role = guild.roles[BOT_ROLE]
        self.remove_roles = AsyncMock(side_effect=self._remove)

    def role_ids(self):
        return {role.id for role in self.roles}

    async def fetched(self):
        """What Guild.fetch_member hands back: a member honest about its roles."""
        self.fetch_count += 1
        hook, self.on_fetch = self.on_fetch, None
        if hook is not None:
            staged = hook()
            if inspect.isawaitable(staged):
                await staged
        return self

    async def _remove(self, *roles, reason=None):
        self.remove_calls.append([role.id for role in roles])
        if self.fail_remove:
            raise RuntimeError("Missing Permissions")
        if self.lie_remove:
            return
        for role in roles:
            if role in self.roles:
                self.roles.remove(role)


class Guild:
    def __init__(self, guild_id=GUILD):
        self.id = int(guild_id)
        self.owner_id = 999
        self.roles = {}
        for role_id, position in ROLE_POSITIONS:
            self.roles[role_id] = Role(role_id, position=position, guild=self)
        self.me = SimpleNamespace(
            id=9000, top_role=self.roles[BOT_ROLE],
            guild_permissions=SimpleNamespace(administrator=False,
                                              manage_roles=True))
        self.members = {}

    def get_role(self, role_id):
        return self.roles.get(int(role_id))

    def get_member(self, user_id):
        return self.members.get(int(user_id))

    def add_role(self, role_id, position=1):
        """Register a role the fixture tables do not know about yet."""
        self.roles[int(role_id)] = Role(role_id, position=position, guild=self)
        return self.roles[int(role_id)]

    async def fetch_member(self, user_id):
        member = self.members.get(int(user_id))
        if member is None:
            raise _NotFound()
        return await member.fetched()


class Bot:
    def __init__(self, guild):
        self.guild = guild

    def get_guild(self, guild_id):
        return self.guild if int(guild_id) == self.guild.id else None


class PageGuild(Guild):
    """A guild whose members can only be discovered by PAGING, like Discord.

    ``fetch_members`` is an async generator with discord.py 2.7.1 semantics: one
    HTTP page of ``min(limit, 1000)`` members strictly after ``after``.
    ``api_members`` may hold members that are NOT in ``guild.members`` — a real
    cache is incomplete, and member discovery must not depend on it. Likewise
    ``fetch_member`` answers from the API, not from the cache.
    """

    def __init__(self, guild_id=GUILD):
        Guild.__init__(self, guild_id)
        self.api_members = []
        self.fetch_calls = []
        self.fail_from_page = None

    def cached(self, member):
        self.members[int(member.id)] = member
        if member not in self.api_members:
            self.api_members.append(member)
        return member

    def uncached(self, member):
        """Served by the API only: never present in ``guild.members``."""
        self.api_members.append(member)
        return member

    async def fetch_members(self, *, limit=1000, after=None):
        self.fetch_calls.append((int(limit), int(getattr(after, "id", 0) or 0)))
        if self.fail_from_page is not None and len(self.fetch_calls) > self.fail_from_page:
            raise RuntimeError("transient members fetch failure")
        after_id = int(getattr(after, "id", 0) or 0)
        remaining = sorted((m for m in self.api_members if int(m.id) > after_id),
                           key=lambda m: int(m.id))
        for member in remaining[:min(int(limit), 1000)]:
            yield member

    async def fetch_member(self, user_id):
        for member in self.api_members:
            if int(member.id) == int(user_id):
                return await member.fetched()
        raise _NotFound()


class _Forbidden(discord.Forbidden):
    """A real discord.Forbidden: 403 Missing Access (ambiguous by nature)."""

    def __init__(self):
        Exception.__init__(self, "Missing Access")


class FetchingBot(Bot):
    """A bot whose guild lookup can be checked against Discord itself."""

    def __init__(self, guild, *, ready=True, fetch_error=None):
        Bot.__init__(self, guild)
        self.ready = ready
        self.fetch_error = fetch_error
        self.fetch_calls = []

    def is_ready(self):
        return self.ready

    async def fetch_guild(self, guild_id):
        self.fetch_calls.append(int(guild_id))
        if self.fetch_error is not None:
            raise self.fetch_error
        return self.guild


class Snapshot:
    """The before/after member snapshot an event carries.

    Only the fields the engine is allowed to read are present, which keeps the
    test honest about "never trust the event snapshot for member state".
    """

    def __init__(self, guild, roles):
        self.id = USER
        self.guild = guild
        self.bot = False
        self.roles = [guild.roles[r] for r in roles]


class World:
    """One guild, one member, one bot - the only source of truth in a test."""

    def __init__(self, held=(), *, guild_id=GUILD, **member_kwargs):
        self.guild = Guild(guild_id)
        for role_id in held:
            if int(role_id) not in self.guild.roles:
                self.guild.add_role(role_id, position=5)
        self.bot = Bot(self.guild)
        self.member = Member(self.guild, roles=held, **member_kwargs)
        self.guild.members[self.member.id] = self.member

    def set_roles(self, *role_ids):
        self.member.roles = [self.guild.roles[int(r)] for r in role_ids]
        return self

    async def event(self, before_ids, after_ids):
        result = await RR.process_member_update(
            self.bot, Snapshot(self.guild, before_ids),
            Snapshot(self.guild, after_ids))
        return result

    async def retry(self):
        return await RR.retry_pending(self.bot)


def pending_rows():
    return db_rows("SELECT guild_id, user_id, role_id FROM role_replacement_pending")


def db_rows(query, args=()):
    from phase1_support import rows as _rows
    return _rows(query, args)


def db_exec(query, args=()):
    execute(query, args)


async def add_rule(keep, conflicts, *, guild_id=GUILD, enabled=1):
    return await RR.save_rule(guild_id, keep, conflicts, enabled=enabled)


async def expect_rejected(label, keep, conflicts):
    try:
        await RR.save_rule(GUILD, keep, conflicts)
    except RR.RoleReplacementError as exc:
        check(label, True)
        return str(exc)
    check(label, False, "the configuration was accepted")
    return ""


# ── 1. Both directions ───────────────────────────────────────────────────

async def test_keep_role_arrives_removes_conflicting():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B, CONFLICT_C])
    world = World(held=(UNRELATED, CONFLICT_B, CONFLICT_C, KEEP))
    result = await world.event({UNRELATED}, {UNRELATED, CONFLICT_B, CONFLICT_C, KEEP})
    check("A arrives: conflicting roles removed",
          world.member.role_ids() == {UNRELATED, KEEP},
          str(world.member.role_ids()))
    check("A arrives: only the conflicting roles were touched",
          sorted(sum(world.member.remove_calls, [])) == [CONFLICT_B, CONFLICT_C],
          str(world.member.remove_calls))
    check("A arrives: unrelated role preserved", UNRELATED in world.member.role_ids())
    check("A arrives: result reports the removals",
          sorted(result["removed"]) == [CONFLICT_B, CONFLICT_C], str(result))
    check("A arrives: no retry markers", pending_rows() == [], str(pending_rows()))


async def test_conflicting_role_arrives_removes_only_itself():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B, CONFLICT_C])
    world = World(held=(KEEP, CONFLICT_B))
    await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("B arrives while A is held: only B removed",
          world.member.role_ids() == {KEEP}, str(world.member.role_ids()))
    check("B arrives: A kept", KEEP in world.member.role_ids())
    check("B arrives: exactly one removal call",
          world.member.remove_calls == [[CONFLICT_B]],
          str(world.member.remove_calls))


async def test_keep_and_conflict_arrive_together():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    await world.event(set(), {KEEP, CONFLICT_B})
    check("simultaneous A+B: A wins", world.member.role_ids() == {KEEP},
          str(world.member.role_ids()))
    check("simultaneous A+B: single verified removal",
          world.member.remove_calls == [[CONFLICT_B]],
          str(world.member.remove_calls))


async def test_unrelated_and_removal_only_updates_do_not_act():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(UNRELATED, CONFLICT_C))
    result = await world.event({UNRELATED}, {UNRELATED, CONFLICT_C})
    check("unrelated addition: nothing removed",
          world.member.remove_calls == [] and result["removed"] == [], str(result))

    # A removal-only event (our own effect, or anyone else's) must not cascade.
    await add_rule(KEEP2, [CONFLICT_D])
    world.set_roles(CONFLICT_D)
    result = await world.event({KEEP2, CONFLICT_D}, {CONFLICT_D})
    check("removal-only update: no cascade",
          world.member.remove_calls == [] and result["evaluated"] is False,
          str(result))
    check("removal of a keep role does not strip its conflicts",
          CONFLICT_D in world.member.role_ids(), str(world.member.role_ids()))


async def test_duplicate_events_are_idempotent():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    await world.event({KEEP}, {KEEP, CONFLICT_B})
    calls_first = list(world.member.remove_calls)
    # The same event replayed: B is no longer on the member, so nothing happens.
    await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("duplicate event: no second removal",
          world.member.remove_calls == calls_first, str(world.member.remove_calls))
    check("duplicate event: no retry marker", pending_rows() == [])


async def test_disabled_rule_is_inert():
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    await RR.set_rule_enabled(GUILD, rule["id"], False)
    world = World(held=(KEEP, CONFLICT_B))
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("disabled rule: nothing removed",
          world.member.remove_calls == [] and result["evaluated"] is False,
          str(result))


# ── 2. Save queues bot reconciliation (dashboard never touches Discord) ──

async def test_saving_a_rule_queues_reconcile_without_direct_discord_calls():
    await reset_database()
    world = World(held=(KEEP, CONFLICT_B, CONFLICT_C))
    snapshot = sorted(world.member.role_ids())
    rule = await add_rule(KEEP, [CONFLICT_B, CONFLICT_C])
    check("save: no immediate Discord call inside save_rule",
          sorted(world.member.role_ids()) == snapshot
          and world.member.remove_calls == [])
    state = await RR.get_reconcile_state(GUILD)
    check("save: reconcile_state marked pending at cursor 0",
          state is not None and state["status"] == "pending"
          and state["next_after_user_id"] == 0 and bool(state["rules_token"]),
          str(state))
    first_token = state["rules_token"]
    await RR.save_rule(GUILD, KEEP, [CONFLICT_B], rule_id=rule["id"])
    state2 = await RR.get_reconcile_state(GUILD)
    check("edit: rules_token changes when conflict set changes",
          state2 is not None and state2["rules_token"] != first_token
          and state2["status"] == "pending" and state2["next_after_user_id"] == 0,
          str(state2))
    await RR.delete_rule(GUILD, rule["id"])
    state3 = await RR.get_reconcile_state(GUILD)
    check("delete: reconcile_state returns to idle when no enabled rules remain",
          state3 is not None and state3["status"] == "idle"
          and state3["rules_token"] == "" and state3["next_after_user_id"] == 0,
          str(state3))
    check("delete: member roles untouched and no pending rows",
          sorted(world.member.role_ids()) == snapshot
          and world.member.remove_calls == []
          and pending_rows() == [])


# ── 3. Validation ────────────────────────────────────────────────────────

async def test_validation():
    await reset_database()
    error = await expect_rejected("validation: keep role in its own conflicts",
                                  KEEP, [KEEP, CONFLICT_B])
    check("validation: self-conflict message names the role",
          str(KEEP) in error, error)

    await expect_rejected("validation: duplicate conflicting roles",
                          KEEP, [CONFLICT_B, CONFLICT_B])
    await expect_rejected("validation: empty conflict list", KEEP, [])
    await expect_rejected("validation: malformed role id", KEEP, ["not-a-role"])

    await add_rule(KEEP, [CONFLICT_B])
    await expect_rejected("validation: second rule for the same keep role",
                          KEEP, [CONFLICT_C])

    # A chain (A > B > C) is a priority ordering, not a contradiction: accepted.
    chain = await add_rule(CONFLICT_B, [CONFLICT_C])
    check("validation: a priority chain A > B > C is accepted",
          chain["keep_role_id"] == CONFLICT_B
          and chain["conflict_role_ids"] == [CONFLICT_C], str(chain))
    await RR.delete_rule(GUILD, chain["id"])

    # A real directed cycle is refused: A removes B while B removes A.
    await expect_rejected("validation: cycle across two rules",
                          CONFLICT_B, [KEEP])

    rules = await RR.list_rules(GUILD)
    check("validation: rejected configurations were not written",
          len(rules) == 1 and rules[0]["keep_role_id"] == KEEP
          and rules[0]["conflict_role_ids"] == [CONFLICT_B], str(rules))

    updated = await RR.save_rule(GUILD, KEEP, [CONFLICT_C], rule_id=rules[0]["id"])
    check("validation: a rule may edit its own conflicting set",
          updated["conflict_role_ids"] == [CONFLICT_C], str(updated))

    second = await add_rule(KEEP2, [CONFLICT_C])
    check("validation: a role may conflict with more than one keep role",
          second["conflict_role_ids"] == [CONFLICT_C], str(second))

    db_exec("INSERT INTO reaction_roles (guild_id, message_id, role_id, "
            "button_label) VALUES (?,?,?,?)", (GUILD, 1, 7201, "RR"))
    await expect_rejected("validation: reaction-panel role refused as a conflict",
                          KEEP2, [7201])
    db_exec("INSERT INTO reaction_roles (guild_id, message_id, role_id, "
            "button_label, required_role_id) VALUES (?,?,?,?,?)",
            (GUILD, 2, 7202, "Dep", 7203))
    await expect_rejected("validation: reaction-panel gate role refused",
                          7300, [7203])

    # Select-menu reaction role options and gates must also be refused.
    sel_id = execute(
        "INSERT INTO reaction_role_selects (guild_id, channel_id, message_id, "
        "row_index, custom_id) VALUES (?,?,?,?,?)",
        (GUILD, 10, 3, 0, "rr_sel:3:0"))
    db_exec("INSERT INTO reaction_role_select_options (select_id, message_id, "
            "role_id, label) VALUES (?,?,?,?)",
            (sel_id, 3, 7204, "SelOpt"))
    await expect_rejected("validation: select-menu option role refused as a conflict",
                          7301, [7204])
    db_exec("INSERT INTO reaction_role_select_options (select_id, message_id, "
            "role_id, label, required_role_id) VALUES (?,?,?,?,?)",
            (sel_id, 3, 7205, "SelDep", 7206))
    await expect_rejected("validation: select-menu gate role refused",
                          7302, [7206])


# ── 4. Ownership protection ──────────────────────────────────────────────

async def test_level_claim_keeps_the_role():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    db_exec("INSERT INTO level_reward_claims (guild_id,user_id,reward_level,"
            "reward_ref,track,status,payload_json,created_at) VALUES "
            "(?,?,?,?,'role','fulfilled',?,CURRENT_TIMESTAMP)",
            (GUILD, USER, 5, "member", json.dumps({"role_id": CONFLICT_B})))
    world = World(held=(KEEP, CONFLICT_B))
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("ownership: fulfilled Level claim keeps the conflicting role",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("ownership: the keep is reported, not silently skipped",
          result["kept"] and "level role claim" in result["kept"][0]["reason"],
          str(result))
    check("ownership: keeping writes no retry marker", pending_rows() == [])


async def test_timed_holding_keeps_the_role():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    db_exec("INSERT INTO timed_holdings (guild_id,user_id,item_name,item_type,"
            "quantity,role_id,expires_at) VALUES (?,?,?,?,1,?,?)",
            (GUILD, USER, "Golden Key", "role", CONFLICT_B, future))
    world = World(held=(KEEP, CONFLICT_B))
    await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("ownership: an unexpired timed holding keeps the role",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))


async def test_equipped_item_keeps_the_role():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    db_exec("INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,"
            "quantity,metadata,source) VALUES (?,?,?,?,1,?,?)",
            (GUILD, USER, "Flame", "role", json.dumps({"role_id": CONFLICT_B}),
             "shop"))
    db_exec("INSERT INTO equipped_roles (guild_id,user_id,item_name,role_id,"
            "entry_key) VALUES (?,?,?,?,NULL)", (GUILD, USER, "Flame", CONFLICT_B))
    world = World(held=(KEEP, CONFLICT_B))
    await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("ownership: an equipped Shop role keeps the role",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))


async def test_timed_reaction_role_keeps_the_role():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    db_exec("INSERT INTO reaction_role_expiry (guild_id,user_id,role_id,"
            "message_id,expires_at) VALUES (?,?,?,?,?)",
            (GUILD, USER, CONFLICT_B, 55, future))
    world = World(held=(KEEP, CONFLICT_B))
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("ownership: a live reaction-role expiry keeps the role",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("ownership: the reaction reason is reported",
          result["kept"] and "timed reaction role" in result["kept"][0]["reason"],
          str(result))


async def test_reaction_requirement_blocks_removal():
    await reset_database()
    # A gate role that is NOT a panel button (those are refused at config time).
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B, 7102))
    # The panel is edited AFTER the rule exists; config-time validation is a
    # snapshot, so the runtime guard is what must hold this line.
    # Panel button grants 7102 and requires CONFLICT_B: losing the gate would
    # make that panel strip 7102 from this member.
    db_exec("INSERT INTO reaction_roles (guild_id, message_id, role_id, "
            "button_label, required_role_id) VALUES (?,?,?,?,?)",
            (GUILD, 77, 7102, "Dep", CONFLICT_B))
    result = await world.event({KEEP, 7102}, {KEEP, CONFLICT_B, 7102})
    check("ownership: a reaction-role gate role is kept",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("ownership: dependent role is not stripped by us",
          7102 in world.member.role_ids(), str(world.member.role_ids()))
    check("ownership: requirement reason reported",
          result["kept"]
          and "reaction-role panel requires" in result["kept"][0]["reason"],
          str(result))


async def test_expired_ownership_does_not_block():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    db_exec("INSERT INTO timed_holdings (guild_id,user_id,item_name,item_type,"
            "quantity,role_id,expires_at) VALUES (?,?,?,?,1,?,?)",
            (GUILD, USER, "Old", "role", CONFLICT_B, past))
    world = World(held=(KEEP, CONFLICT_B))
    await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("ownership: an expired holding does not block the replacement",
          world.member.role_ids() == {KEEP}, str(world.member.role_ids()))


# ── 5. Stale snapshots, lock races and configuration drift ───────────────

async def test_stale_snapshot_keep_role_already_gone():
    """The event says A arrived; by the time we look, A is gone again.

    Both directions must re-check the KEEP role against authoritative state, not
    just the conflicting one, or a stale event removes a role the member is no
    longer meant to lose.
    """
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(CONFLICT_B,))        # A was removed before we looked
    result = await world.event({CONFLICT_B}, {KEEP, CONFLICT_B})
    check("stale keep: the conflicting role survives",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("stale keep: reported as a decision, not a failure",
          result["removed"] == [] and result["events"]
          and result["events"][0]["status"] == "keep_absent", str(result))
    check("stale keep: no retry marker is written, nothing is owed",
          pending_rows() == [], str(pending_rows()))

    # Same guarantee in the other direction: B arrives while A is held, then A
    # is lost before the removal runs.
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(CONFLICT_B,))     # the event says A is held; it is not
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("stale keep (reverse): the conflicting role survives",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("stale keep (reverse): keep_absent reported",
          result["removed"] == [] and result["events"]
          and result["events"][0]["status"] == "keep_absent", str(result))


async def test_keep_role_lost_while_waiting_for_the_slot_lock():
    """A is lost after the caller decided, but before the in-lock read."""
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    world.member.on_fetch = lambda: world.set_roles(CONFLICT_B)
    result = await world.event({CONFLICT_B}, {KEEP, CONFLICT_B})  # A "arrived"
    check("in-lock keep check: the conflicting role survives",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("in-lock keep check: nothing was even attempted",
          world.member.remove_calls == [], str(world.member.remove_calls))
    check("in-lock keep check: reported as keep_absent",
          result["events"][0]["status"] == "keep_absent", str(result))
    check("in-lock keep check: no retry marker", pending_rows() == [],
          str(pending_rows()))


async def test_equip_wins_the_race_inside_the_slot_lock():
    """An equip records its entitlement just before the in-lock read.

    The ownership gate must see it, because the gate is now re-run against a
    member read taken while the same slot_lock the equip takes is held.
    """
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP,))               # B arrives during the race

    async def equip_lands():
        world.set_roles(KEEP, CONFLICT_B)
        db_exec("INSERT INTO inventory_items (guild_id,user_id,item_name,"
                "item_type,quantity,metadata,source) VALUES (?,?,?,?,1,?,?)",
                (GUILD, USER, "Flame", "role", json.dumps({"role_id": CONFLICT_B}),
                 "shop"))
        db_exec("INSERT INTO equipped_roles (guild_id,user_id,item_name,role_id,"
                "entry_key) VALUES (?,?,?,?,NULL)", (GUILD, USER, "Flame", CONFLICT_B))

    world.member.on_fetch = equip_lands
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("lock race: the freshly equipped role is preserved",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("lock race: the ownership gate is what saved it",
          result["events"] and result["events"][0]["status"] == "kept"
          and "owned role item" in result["events"][0]["reason"],
          str(result["events"]))
    check("lock race: nothing was sent to Discord",
          world.member.remove_calls == [], str(world.member.remove_calls))
    check("lock race: no retry marker", pending_rows() == [], str(pending_rows()))


async def _failed_pending_then(mutate, *, keep=KEEP, conflict=CONFLICT_B):
    """A failed removal that leaves one durable pending row, then a mutation."""
    await reset_database()
    rule = await add_rule(keep, [conflict])
    world = World(held=(keep, conflict), fail_remove=True)
    await world.event({keep}, {keep, conflict})
    before = pending_rows()
    await mutate(rule)
    world.member.fail_remove = False
    world.member.remove_calls.clear()   # ignore the attempt that failed
    summary = await world.retry()
    return rule, world, before, summary


async def test_an_equip_holding_the_slot_lock_is_not_overtaken():
    """The genuine race: an equip holds slot_lock while it records entitlement.

    A deterministic interleaving - the equip grants the role FIRST and writes its
    entitlement a moment later, all while holding the lock. If the removal
    decision is taken before the lock (the pre-fix order) it sees no
    entitlement yet and strips a role the member has just been granted. Taking
    the decision inside the lock forces it to wait and re-read.
    """
    from utils.equip_engine import slot_lock

    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP,))
    role_granted = asyncio.Event()

    async def equip():
        async with slot_lock(GUILD, USER):
            world.set_roles(KEEP, CONFLICT_B)      # the role lands...
            role_granted.set()
            await asyncio.sleep(0.05)              # ...entitlement written later
            db_exec("INSERT INTO inventory_items (guild_id,user_id,item_name,"
                    "item_type,quantity,metadata,source) VALUES (?,?,?,?,1,?,?)",
                    (GUILD, USER, "Flame", "role",
                     json.dumps({"role_id": CONFLICT_B}), "shop"))
            db_exec("INSERT INTO equipped_roles (guild_id,user_id,item_name,"
                    "role_id,entry_key) VALUES (?,?,?,?,NULL)",
                    (GUILD, USER, "Flame", CONFLICT_B))

    equip_task = asyncio.create_task(equip())
    await role_granted.wait()
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    await equip_task

    check("lock ordering: the freshly equipped role survives the race",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("lock ordering: the ownership gate decided, not Discord",
          world.member.remove_calls == [], str(world.member.remove_calls))
    check("lock ordering: reported as kept for ownership",
          result["events"] and result["events"][0]["status"] == "kept"
          and "owned role item" in result["events"][0]["reason"],
          str(result["events"]))


async def _chain_world(keep, conflict, d_role, *, held, before, after):
    """A > B > D with the ids handed in, so the caller controls ordering."""
    await reset_database()
    await add_rule(keep, [conflict])
    await add_rule(conflict, [d_role])
    world = World(held=held)
    result = await world.event(before, after)
    return world, result


async def test_chain_b_added_while_a_and_d_are_held():
    """A > B > D, A and D already held, B newly added: remove B, keep D.

    B is being displaced by A, so B must not get to run its own rule and strip
    D in the same pass. This is the reproduction from the review.
    """
    world, result = await _chain_world(
        KEEP, CONFLICT_B, CONFLICT_D,
        held=(KEEP, CONFLICT_D, CONFLICT_B),
        before={KEEP, CONFLICT_D}, after={KEEP, CONFLICT_D, CONFLICT_B})
    check("chain/held: B is removed", result["removed"] == [CONFLICT_B],
          str(result))
    check("chain/held: D is preserved", CONFLICT_D in world.member.role_ids(),
          str(world.member.role_ids()))
    check("chain/held: A survives", KEEP in world.member.role_ids(),
          str(world.member.role_ids()))


async def test_chain_a_and_b_arrive_together():
    """Same chain, but A and B arrive in one update while D is held."""
    world, result = await _chain_world(
        KEEP, CONFLICT_B, CONFLICT_D,
        held=(CONFLICT_D, KEEP, CONFLICT_B),
        before={CONFLICT_D}, after={CONFLICT_D, KEEP, CONFLICT_B})
    check("chain/simultaneous: B is removed", result["removed"] == [CONFLICT_B],
          str(result))
    check("chain/simultaneous: D is preserved",
          CONFLICT_D in world.member.role_ids(), str(world.member.role_ids()))


async def test_chain_is_independent_of_role_id_order():
    """The same chain with the ids reversed must behave identically.

    Iterating roles by id, or trusting set/dict order, makes the A > B > D
    outcome depend on which role is looked at first. Swapping the numeric order
    of the whole chain proves the result comes from the rules, not the ids.
    """
    # Low-to-high ids (the natural case).
    forward, forward_result = await _chain_world(
        4301, 4302, 4303,
        held=(4301, 4303, 4302),
        before={4301, 4303}, after={4301, 4303, 4302})
    check("chain/id order forward: only B removed",
          forward_result["removed"] == [4302], str(forward_result))
    check("chain/id order forward: D preserved",
          4303 in forward.member.role_ids(), str(forward.member.role_ids()))

    # The same three roles with the numbers inverted: A > B > D stays A > B > D
    # logically, but B now has the LOWEST id and D the HIGHEST.
    reverse, reverse_result = await _chain_world(
        4503, 4502, 4501,
        held=(4503, 4501, 4502),
        before={4503, 4501}, after={4503, 4501, 4502})
    check("chain/id order reversed: only B removed",
          reverse_result["removed"] == [4502], str(reverse_result))
    check("chain/id order reversed: D preserved",
          4501 in reverse.member.role_ids(), str(reverse.member.role_ids()))


async def test_chain_outcome_does_not_use_set_iteration_order():
    """Same ids, different insertion order into the added-role set."""
    outcomes = []
    for order in ((KEEP, CONFLICT_B), (CONFLICT_B, KEEP)):
        await reset_database()
        await add_rule(KEEP, [CONFLICT_B])
        await add_rule(CONFLICT_B, [CONFLICT_D])
        world = World(held=(CONFLICT_D,))
        world.set_roles(CONFLICT_D, *order)
        # The event snapshot's role order is what varies; the engine sees sets.
        after = {CONFLICT_D}
        for role in order:
            after.add(role)
        result = await world.event({CONFLICT_D}, after)
        outcomes.append((tuple(sorted(result["removed"])),
                         CONFLICT_D in world.member.role_ids()))
    check("chain/iteration order: both snapshot orders agree",
          outcomes[0] == outcomes[1] == ((CONFLICT_B,), True), str(outcomes))


# ── 6b. Ownership source unavailable vs. confirmed entitlement ───────────

class _OwnershipDown:
    """Stand-in for utils.role_replacement.role_removal_verdict being unreadable."""

    def __init__(self, message="ownership could not be verified (store unavailable)"):
        self.message = message
        self.calls = 0

    async def __call__(self, *_args, **_kwargs):
        self.calls += 1
        raise RR.OwnershipUnavailable(self.message)


async def test_unanswered_ownership_keeps_the_retry_row():
    """A source we could not read must not erase the pending removal.

    "Could not check" is not "nobody else owns it": the role stays, but the
    retry has to survive so a later sweep can finish the job.
    """
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    down = _OwnershipDown()
    original = RR.role_removal_verdict
    RR.role_removal_verdict = down
    try:
        result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    finally:
        RR.role_removal_verdict = original

    check("source down: the role is NOT removed",
          result["removed"] == [] and CONFLICT_B in world.member.role_ids(),
          str(result))
    check("source down: never sent a removal to Discord",
          world.member.remove_calls == [], str(world.member.remove_calls))
    check("source down: the check was actually attempted", down.calls >= 1,
          str(down.calls))
    check("source down: reported as unverified, not as a keep decision",
          result["events"] and result["events"][0]["status"] == "unverified",
          str(result["events"]))
    check("source down: the retry row SURVIVES",
          pending_rows() == [(GUILD, USER, CONFLICT_B)], str(pending_rows()))


async def test_transient_ownership_failure_then_success_completes():
    """After the source recovers the retry completes, conditions permitting."""
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    down = _OwnershipDown()
    original = RR.role_removal_verdict
    RR.role_removal_verdict = down
    try:
        await world.event({KEEP}, {KEEP, CONFLICT_B})
    finally:
        RR.role_removal_verdict = original
    check("recovery: precondition - a retry row exists",
          pending_rows() == [(GUILD, USER, CONFLICT_B)], str(pending_rows()))
    check("recovery: precondition - the role is still held",
          CONFLICT_B in world.member.role_ids())

    # The source is readable again; nothing else changed.
    summary = await world.retry()
    check("recovery: the retry now completes the removal",
          summary["removed"] == 1 and pending_rows() == [], str(summary))
    check("recovery: the role is gone",
          CONFLICT_B not in world.member.role_ids(), str(world.member.role_ids()))


async def test_recovery_does_not_remove_when_the_keep_role_is_gone():
    """Recovery alone is not enough: the rule conditions are re-checked."""
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    down = _OwnershipDown()
    original = RR.role_removal_verdict
    RR.role_removal_verdict = down
    try:
        await world.event({KEEP}, {KEEP, CONFLICT_B})
    finally:
        RR.role_removal_verdict = original

    world.set_roles(CONFLICT_B)          # the keep role is lost before retry
    summary = await world.retry()
    check("recovery/keep gone: the conflicting role survives",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("recovery/keep gone: nothing attempted",
          world.member.remove_calls == [], str(world.member.remove_calls))
    check("recovery/keep gone: the row is cancelled, not retried forever",
          summary["cleared"] == 1 and pending_rows() == [], str(summary))


async def test_confirmed_entitlement_is_terminal_not_an_endless_retry():
    """A real entitlement keeps the role AND drops the row, permanently."""
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    db_exec("INSERT INTO level_reward_claims (guild_id,user_id,reward_level,"
            "reward_ref,track,status,payload_json,created_at) VALUES "
            "(?,?,?,?,'role','fulfilled',?,CURRENT_TIMESTAMP)",
            (GUILD, USER, 5, "member", json.dumps({"role_id": CONFLICT_B})))
    world = World(held=(KEEP, CONFLICT_B))
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("entitled: a terminal keep decision",
          result["kept"] and result["events"][0]["status"] == "kept",
          str(result["events"]))
    check("entitled: no retry row is created", pending_rows() == [],
          str(pending_rows()))
    # Retrying must not resurrect the removal either.
    summary = await world.retry()
    check("entitled: a later sweep removes nothing",
          summary["removed"] == 0 and CONFLICT_B in world.member.role_ids(),
          str(summary))
    check("entitled: still no retry row", pending_rows() == [],
          str(pending_rows()))


async def test_confirmed_entitlement_clears_an_existing_retry_row():
    """A forced pending row is cancelled once ownership is confirmed."""
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    db_exec("INSERT INTO role_replacement_pending (guild_id,user_id,role_id,"
            "rule_id,attempts,last_error,created_at,updated_at) VALUES (?,?,?,?,1,?,?,?)",
            (GUILD, USER, CONFLICT_B, rule["id"], "boom", "x", "x"))
    db_exec("INSERT INTO level_reward_claims (guild_id,user_id,reward_level,"
            "reward_ref,track,status,payload_json,created_at) VALUES "
            "(?,?,?,?,'role','fulfilled',?,CURRENT_TIMESTAMP)",
            (GUILD, USER, 5, "member", json.dumps({"role_id": CONFLICT_B})))
    world = World(held=(KEEP, CONFLICT_B))
    summary = await world.retry()
    check("entitled/retry: the role is kept",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("entitled/retry: the row is cleared as a decision",
          summary["cleared"] == 1 and pending_rows() == [], str(summary))


async def test_unanswered_ownership_during_retry_keeps_the_row():
    """The same distinction holds on the retry path, not just on events."""
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    db_exec("INSERT INTO role_replacement_pending (guild_id,user_id,role_id,"
            "rule_id,attempts,last_error,created_at,updated_at) VALUES (?,?,?,?,1,?,?,?)",
            (GUILD, USER, CONFLICT_B, rule["id"], "boom", "x", "x"))
    world = World(held=(KEEP, CONFLICT_B))
    down = _OwnershipDown()
    original = RR.role_removal_verdict
    RR.role_removal_verdict = down
    try:
        summary = await world.retry()
    finally:
        RR.role_removal_verdict = original
    check("retry/source down: nothing removed",
          CONFLICT_B in world.member.role_ids() and summary["removed"] == 0,
          str(summary))
    check("retry/source down: the row is NOT deleted",
          summary["pending"] == 1 and pending_rows() == [(GUILD, USER, CONFLICT_B)],
          str(summary))
    check("retry/source down: the attempt was counted",
          db_rows("SELECT attempts FROM role_replacement_pending")[0][0] >= 1)


async def test_retry_respects_a_disabled_rule():
    async def disable(rule):
        await RR.set_rule_enabled(GUILD, rule["id"], False)

    rule, world, before, summary = await _failed_pending_then(disable)
    check("retry/disabled: a pending row was created to begin with",
          before == [(GUILD, USER, CONFLICT_B)], str(before))
    check("retry/disabled: the role is NOT removed",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("retry/disabled: never even attempted",
          world.member.remove_calls == [], str(world.member.remove_calls))
    check("retry/disabled: the row is cancelled, not left pending",
          summary["removed"] == 0 and summary["cleared"] == 1
          and pending_rows() == [], str(summary))


async def test_retry_respects_a_deleted_rule():
    async def delete(rule):
        await RR.delete_rule(GUILD, rule["id"])

    rule, world, before, summary = await _failed_pending_then(delete)
    check("retry/deleted: the role is NOT removed",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("retry/deleted: never even attempted",
          world.member.remove_calls == [], str(world.member.remove_calls))
    check("retry/deleted: the row is cancelled",
          summary["cleared"] == 1 and pending_rows() == [], str(summary))


async def test_retry_respects_the_conflict_being_edited_away():
    async def edit(rule):
        await RR.save_rule(GUILD, KEEP, [CONFLICT_C], rule_id=rule["id"])

    rule, world, before, summary = await _failed_pending_then(edit)
    check("retry/edited: the removed conflict is no longer configured",
          CONFLICT_B not in (await RR.get_rule(GUILD, rule["id"]))["conflict_role_ids"],
          str(await RR.get_rule(GUILD, rule["id"])))
    check("retry/edited: the role is NOT removed",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("retry/edited: the row is cancelled",
          summary["cleared"] == 1 and pending_rows() == [], str(summary))


async def test_retry_respects_a_pending_row_with_no_rule():
    """A row that names no rule has nothing to justify it: keep the role."""
    await reset_database()
    db_exec("INSERT INTO role_replacement_pending (guild_id,user_id,role_id,"
            "rule_id,attempts,last_error,created_at,updated_at) "
            "VALUES (?,?,?,NULL,1,?,?,?)",
            (GUILD, USER, CONFLICT_B, "boom", "x", "x"))
    world = World(held=(CONFLICT_B,))
    summary = await world.retry()
    check("retry/no rule: the role is NOT removed",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("retry/no rule: the orphan row is cancelled",
          summary["cleared"] == 1 and pending_rows() == [], str(summary))


async def test_retry_respects_a_keep_role_lost_before_the_retry():
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    db_exec("INSERT INTO role_replacement_pending (guild_id,user_id,role_id,"
            "rule_id,attempts,last_error,created_at,updated_at) VALUES (?,?,?,?,1,?,?,?)",
            (GUILD, USER, CONFLICT_B, rule["id"], "boom", "x", "x"))
    world = World(held=(CONFLICT_B,))        # A is gone by retry time
    summary = await world.retry()
    check("retry/keep lost: the conflicting role survives",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("retry/keep lost: nothing was attempted",
          world.member.remove_calls == [], str(world.member.remove_calls))
    check("retry/keep lost: the row is cleared",
          summary["removed"] == 0 and summary["cleared"] == 1
          and pending_rows() == [], str(summary))


async def test_retry_with_an_unreadable_rule_keeps_waiting():
    """A failed configuration read must never be read as "not configured"."""
    from unittest.mock import patch
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    db_exec("INSERT INTO role_replacement_pending (guild_id,user_id,role_id,"
            "rule_id,attempts,last_error,created_at,updated_at) VALUES (?,?,?,?,1,?,?,?)",
            (GUILD, USER, CONFLICT_B, rule["id"], "boom", "x", "x"))
    world = World(held=(KEEP, CONFLICT_B))

    async def boom(*_a, **_k):
        raise RuntimeError("config store unavailable")

    with patch.object(RR, "get_rule", boom):
        summary = await world.retry()
    check("retry/unreadable config: the role is NOT removed",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("retry/unreadable config: the row stays pending, not cancelled",
          summary["pending"] == 1 and summary["cleared"] == 0
          and bool(pending_rows()), str(summary))
    check("retry/unreadable config: nothing was attempted",
          world.member.remove_calls == [], str(world.member.remove_calls))


async def test_retry_still_applies_a_genuinely_pending_removal():
    """The configuration checks must not turn into a blanket refusal."""
    async def noop(_rule):
        return None

    rule, world, before, summary = await _failed_pending_then(noop)
    check("retry/applies: a still-configured removal does go through",
          summary["removed"] == 1 and pending_rows() == [], str(summary))
    check("retry/applies: the role is gone",
          CONFLICT_B not in world.member.role_ids(), str(world.member.role_ids()))


# ── 5. Discord failures and retries ──────────────────────────────────────

async def test_permission_failure_records_retry_then_succeeds():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B), fail_remove=True)
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("failure: reported as failed, never as removed",
          result["removed"] == [] and result["failed"], str(result))
    check("failure: a durable retry row exists",
          pending_rows() == [(GUILD, USER, CONFLICT_B)], str(pending_rows()))
    check("failure: the role is still on the member",
          CONFLICT_B in world.member.role_ids())

    world.member.fail_remove = False
    summary = await world.retry()
    check("retry: removal succeeded", summary["removed"] == 1, str(summary))
    check("retry: retry row cleared", pending_rows() == [], str(pending_rows()))
    check("retry: role gone from the member",
          CONFLICT_B not in world.member.role_ids())


async def test_unconfirmed_removal_is_not_success():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B), lie_remove=True)
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("unconfirmed: not reported as removed", result["removed"] == [],
          str(result))
    check("unconfirmed: retry row recorded",
          pending_rows() == [(GUILD, USER, CONFLICT_B)], str(pending_rows()))

    # Now Discord confirms the role is gone (removed out of band): retry clears.
    world.set_roles(KEEP)
    summary = await world.retry()
    check("unconfirmed: retry records the resolution",
          summary["cleared"] == 1 and pending_rows() == [], str(summary))


async def test_hierarchy_failure_is_reported_and_kept_pending():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    world.guild.roles[CONFLICT_B].position = 80     # above the bot's own role
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("hierarchy: blocked before any Discord call",
          world.member.remove_calls == [] and result["blocked"], str(result))
    check("hierarchy: the reason names the hierarchy",
          "above" in (result["blocked"][0]["reason"] or "").lower(),
          str(result["blocked"]))
    check("hierarchy: a retry row exists while it stays unassignable",
          pending_rows() == [(GUILD, USER, CONFLICT_B)], str(pending_rows()))
    summary = await world.retry()
    check("hierarchy: retry keeps waiting, never claims success",
          summary["pending"] == 1 and bool(pending_rows()), str(summary))
    # Once the role is moved back below the bot's role the retry succeeds.
    world.guild.roles[CONFLICT_B].position = 9
    summary = await world.retry()
    check("hierarchy: retry succeeds once it becomes assignable",
          summary["removed"] == 1 and pending_rows() == [], str(summary))


async def test_deleted_conflicting_role_clears_pending():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    db_exec("INSERT INTO role_replacement_pending (guild_id,user_id,role_id,"
            "attempts,last_error,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
            (GUILD, USER, CONFLICT_B, 1, "boom", "x", "x"))
    world = World(held=(KEEP,))
    del world.guild.roles[CONFLICT_B]
    summary = await world.retry()
    check("deleted role: pending row cleared",
          summary["cleared"] == 1 and pending_rows() == [], str(summary))


async def test_member_left_the_guild_clears_pending():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    db_exec("INSERT INTO role_replacement_pending (guild_id,user_id,role_id,"
            "attempts,last_error,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
            (GUILD, USER, CONFLICT_B, 1, "boom", "x", "x"))
    world = World(held=())
    del world.guild.members[USER]
    summary = await world.retry()
    check("member absent: pending row cleared, not reported as a removal",
          summary["cleared"] == 1 and summary["removed"] == 0
          and pending_rows() == [], str(summary))


async def test_unreadable_ownership_fails_closed():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))

    async def boom(*args, **kwargs):
        raise RuntimeError("store unavailable")

    original = RR.role_removal_verdict
    RR.role_removal_verdict = boom
    try:
        result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    finally:
        RR.role_removal_verdict = original
    check("fail closed: an unreadable ownership store keeps the role",
          result["removed"] == [] and result["failed"], str(result))
    check("fail closed: the reason says it could not be verified",
          "could not be verified" in (result["failed"][0]["reason"] or ""),
          str(result["failed"]))
    check("fail closed: nothing was removed from the member",
          CONFLICT_B in world.member.role_ids(),
          str(world.member.role_ids()))


# ── 6. Runtime visibility ────────────────────────────────────────────────

async def test_rule_is_visible_without_restart():
    await reset_database()
    world = World(held=(KEEP, CONFLICT_B))
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("no rule yet: nothing happens",
          world.member.remove_calls == [] and result["evaluated"] is False,
          str(result))
    await add_rule(KEEP, [CONFLICT_B])
    # No cache to invalidate, no reload: the very next update honours the rule.
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("rule saved mid-process is honoured by the next update",
          result["removed"] == [CONFLICT_B], str(result))
    check("runtime visibility: role actually removed",
          world.member.role_ids() == {KEEP}, str(world.member.role_ids()))


async def test_guild_isolation():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B], guild_id=GUILD)
    other = GUILD + 500
    world = World(held=(KEEP, CONFLICT_B), guild_id=other)
    result = await world.event({KEEP}, {KEEP, CONFLICT_B})
    check("guild isolation: another guild's rule does not apply",
          result["evaluated"] is False and world.member.remove_calls == [],
          str(result))
    check("guild isolation: rules are per guild",
          await RR.list_rules(other) == [])


async def test_chain_ordering_is_deterministic():
    await reset_database()
    # Rule 1: A displaces B. Rule 2: B displaces D.  (A > B > D, no cycle)
    await add_rule(KEEP, [CONFLICT_B])
    await add_rule(CONFLICT_B, [CONFLICT_D])
    world = World(held=(CONFLICT_D, KEEP, CONFLICT_B))
    result = await world.event({CONFLICT_D}, {CONFLICT_D, KEEP, CONFLICT_B})
    check("chain: B removed because A displaced it",
          result["removed"] == [CONFLICT_B], str(result))
    check("chain: D (only B displaces it) is untouched, no cascade",
          CONFLICT_D in world.member.role_ids(), str(world.member.role_ids()))
    check("chain: A survives", KEEP in world.member.role_ids())


async def test_schema_is_additive():
    await reset_database()
    tables = {r[0] for r in db_rows(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("role_replacement_rules", "role_replacement_conflicts",
                  "role_replacement_pending", "role_replacement_reconcile_state"):
        check(f"schema: {table} exists", table in tables)
    columns = [r[1] for r in db_rows("PRAGMA table_info(role_replacement_rules)")]
    check("schema: expected rule columns",
          columns == ["id", "guild_id", "keep_role_id", "enabled",
                      "created_at", "updated_at"], str(columns))
    rec_cols = [r[1] for r in db_rows("PRAGMA table_info(role_replacement_reconcile_state)")]
    check("schema: expected reconcile_state columns",
          rec_cols == ["guild_id", "rules_token", "next_after_user_id",
                       "status", "updated_at"], str(rec_cols))

    # Concurrent init_db() invocations must succeed cleanly and preserve rows.
    await add_rule(KEEP, [CONFLICT_B])
    from database import init_db
    await asyncio.gather(init_db(), init_db(), init_db())
    check("schema: concurrent init_db() preserves existing rules and reconcile state",
          len(await RR.list_rules(GUILD)) == 1
          and (await RR.get_reconcile_state(GUILD)) is not None)


async def test_select_menu_requirement_hold_at_runtime():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    # Insert select-menu option directly AFTER rule creation (simulating panel
    # added after rule existed) to verify runtime _reaction_requirement_hold.
    sel_id = execute(
        "INSERT INTO reaction_role_selects (guild_id, channel_id, message_id, "
        "row_index, custom_id) VALUES (?,?,?,?,?)",
        (GUILD, 10, 99, 0, "rr_sel:99:0"))
    db_exec("INSERT INTO reaction_role_select_options (select_id, message_id, "
            "role_id, label, required_role_id) VALUES (?,?,?,?,?)",
            (sel_id, 99, UNRELATED, "DependentSelectRole", CONFLICT_B))
    world = World(held=(KEEP, CONFLICT_B, UNRELATED))
    result = await world.event({UNRELATED}, {KEEP, CONFLICT_B, UNRELATED})
    check("select-menu requirement hold: conflicting gate role is preserved",
          CONFLICT_B in world.member.role_ids(), str(world.member.role_ids()))
    check("select-menu requirement hold: reported as kept",
          result["kept"] and "reaction-role panel requires it" in result["kept"][0]["reason"],
          str(result))


async def test_existing_member_reconciliation_interruption_and_resume():
    await reset_database()
    world = World(held=(KEEP, CONFLICT_B))
    # Populate 5 existing members (IDs 1001..1005)
    world.guild.members.clear()
    m1 = Member(world.guild, user_id=1001, roles=(KEEP, CONFLICT_B))
    m2 = Member(world.guild, user_id=1002, roles=(KEEP, CONFLICT_C))
    m3 = Member(world.guild, user_id=1003, roles=(KEEP, CONFLICT_B), fail_remove=True)
    m4 = Member(world.guild, user_id=1004, roles=(CONFLICT_B,))  # no keep role
    m5 = Member(world.guild, user_id=1005, roles=(KEEP, CONFLICT_B, CONFLICT_C))
    # Equip item on m5 for CONFLICT_C so ownership gate protects CONFLICT_C while removing CONFLICT_B
    db_exec("INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,"
            "quantity,metadata,source) VALUES (?,?,?,?,1,?,?)",
            (GUILD, 1005, "Shield", "role", json.dumps({"role_id": CONFLICT_C}), "shop"))
    db_exec("INSERT INTO equipped_roles (guild_id,user_id,item_name,role_id,entry_key) "
            "VALUES (?,?,?,?,NULL)", (GUILD, 1005, "Shield", CONFLICT_C))
    for m in (m1, m2, m3, m4, m5):
        world.guild.members[m.id] = m

    await add_rule(KEEP, [CONFLICT_B, CONFLICT_C])

    # Batch 1 (size 2): processes 1001 and 1002, pauses at next_after_user_id=1002
    b1 = await RR.reconcile_guild_batch(world.bot, world.guild, batch_size=2)
    state1 = await RR.get_reconcile_state(GUILD)
    check("reconcile batch 1: bounded to 2 members and status=running",
          b1["scanned"] == 2 and b1["removed"] == 2
          and state1["status"] == "running"
          and state1["next_after_user_id"] == 1002, f"{b1} / {state1}")
    check("reconcile batch 1: m1 & m2 cleaned, m3..m5 untouched yet",
          m1.role_ids() == {KEEP} and m2.role_ids() == {KEEP}
          and CONFLICT_B in m5.role_ids())

    # Simulate restart recovery: state is in SQLite; next batch resumes after 1002!
    # m3 fails removal -> must be recorded in role_replacement_pending BEFORE cursor advances.
    b2 = await RR.reconcile_guild_batch(world.bot, world.guild, batch_size=2)
    state2 = await RR.get_reconcile_state(GUILD)
    check("reconcile batch 2 (resume): scanned 1003 & 1004, cursor at 1004",
          b2["scanned"] == 2 and b2["failed"] == 1
          and state2["status"] == "running"
          and state2["next_after_user_id"] == 1004, f"{b2} / {state2}")
    check("reconcile batch 2: m3 failure recorded in role_replacement_pending",
          (GUILD, 1003, CONFLICT_B) in set(pending_rows()), str(pending_rows()))
    check("reconcile batch 2: m4 without keep role untouched",
          m4.role_ids() == {CONFLICT_B})

    # Batch 3: finishes m5 (removes CONFLICT_B, keeps owned CONFLICT_C) -> completed!
    b3 = await RR.reconcile_guild_batch(world.bot, world.guild, batch_size=2)
    state3 = await RR.get_reconcile_state(GUILD)
    check("reconcile batch 3: finishes m5 and marks status=completed",
          b3["scanned"] == 1 and b3["removed"] == 1 and b3["kept"] == 1
          and state3["status"] == "completed"
          and state3["next_after_user_id"] == 1005, f"{b3} / {state3}")
    check("reconcile batch 3: m5 lost unowned conflict B, kept Shop-equipped C",
          m5.role_ids() == {KEEP, CONFLICT_C}, str(m5.role_ids()))

    # Subsequent batch when already completed is an idempotent no-op
    b4 = await RR.reconcile_guild_batch(world.bot, world.guild, batch_size=2)
    check("reconcile completed: subsequent call is idempotent no-op",
          b4["ran"] is False and b4["status"] == "completed", str(b4))

    # Retry loop resolves m3 once permission is restored
    m3.fail_remove = False
    retry_sum = await RR.retry_pending(world.bot)
    check("reconcile + retry: failed reconciliation removal recovered via retry_pending",
          retry_sum["removed"] == 1 and m3.role_ids() == {KEEP}
          and pending_rows() == [], f"{retry_sum} / {m3.role_ids()}")


async def test_rule_edit_during_reconciliation_invalidates_cursor_and_concurrency_guard():
    await reset_database()
    world = World(held=(KEEP, CONFLICT_B))
    world.guild.members.clear()
    m1 = Member(world.guild, user_id=2001, roles=(KEEP, CONFLICT_B, CONFLICT_C))
    m2 = Member(world.guild, user_id=2002, roles=(KEEP, CONFLICT_B, CONFLICT_C))
    world.guild.members[2001] = m1
    world.guild.members[2002] = m2

    rule = await add_rule(KEEP, [CONFLICT_B])

    # Hook m1's fetch so that mid-batch:
    # 1) A second concurrent reconcile_guild_batch call tries to enter (must return busy), AND
    # 2) An admin edits the rule to also conflict with CONFLICT_C (changing rules_token!).
    concurrent_result = {}

    async def mid_batch_hook():
        concurrent_result["second"] = await RR.reconcile_guild_batch(
            world.bot, world.guild, batch_size=1)
        await RR.save_rule(GUILD, KEEP, [CONFLICT_B, CONFLICT_C], rule_id=rule["id"])

    m1.on_fetch = mid_batch_hook
    b1 = await RR.reconcile_guild_batch(world.bot, world.guild, batch_size=1)
    state_after = await RR.get_reconcile_state(GUILD)
    check("concurrent worker guard: duplicate worker returned busy without scanning",
          concurrent_result.get("second", {}).get("status") == "busy"
          and concurrent_result.get("second", {}).get("ran") is False,
          str(concurrent_result))
    check("mid-batch rule edit: stale cursor invalidated and reset to 0 for new token",
          b1["status"] == "invalidated_restarted"
          and state_after["next_after_user_id"] == 0
          and state_after["status"] == "pending", f"{b1} / {state_after}")

    # Next pass starts from user 0 under the new rules_token and removes CONFLICT_C from m1 & m2!
    b2 = await RR.reconcile_guild_batch(world.bot, world.guild, batch_size=10)
    check("mid-batch rule edit: restarted pass cleans m1 and m2 under updated rule",
          b2["status"] == "completed"
          and m1.role_ids() == {KEEP} and m2.role_ids() == {KEEP},
          f"{b2} / m1={m1.role_ids()} m2={m2.role_ids()}")


async def test_member_join_and_chain_reconciliation():
    await reset_database()
    # Chain A > B > D: if member joins holding {A, B, D}, B is removed and D stays!
    await add_rule(KEEP, [CONFLICT_B])
    await add_rule(CONFLICT_B, [CONFLICT_D])
    world = World(held=(KEEP, CONFLICT_B, CONFLICT_D))
    res = await RR.reconcile_member(world.bot, world.member)
    check("on_member_join chain: A displaces B, so B does not displace D",
          res["removed"] == [CONFLICT_B]
          and world.member.role_ids() == {KEEP, CONFLICT_D},
          f"{res} / {world.member.role_ids()}")


# ── Existing-member reconciliation: startup recovery ─────────────────────

async def test_completed_scan_rearms_after_startup_and_reconciles_offline_changes():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP,))
    world.guild.members.clear()
    m1 = Member(world.guild, user_id=3001, roles=(KEEP, CONFLICT_B))
    m2 = Member(world.guild, user_id=3002, roles=(KEEP,))
    world.guild.members[3001] = m1
    world.guild.members[3002] = m2

    first = await RR.reconcile_guild_batch(world.bot, world.guild)
    state = await RR.get_reconcile_state(GUILD)
    check("startup: the first pass scans the guild and completes",
          first["status"] == "completed" and state["status"] == "completed",
          f"{first} / {state}")
    check("startup: m1 was reconciled by the first pass",
          m1.role_ids() == {KEEP}, str(m1.role_ids()))

    # While the bot is offline m2 gains the conflict role: no event is ever
    # delivered for it.
    m2.roles = [world.guild.roles[KEEP], world.guild.roles[CONFLICT_B]]
    stale = await RR.reconcile_guild_batch(world.bot, world.guild)
    check("startup: a completed scan is inert for the same rules token",
          stale["ran"] is False and CONFLICT_B in m2.role_ids(), str(stale))

    summary = await RR.rearm_completed_scans()
    state = await RR.get_reconcile_state(GUILD)
    check("startup: the completed scan is re-armed at cursor 0",
          summary["rearmed"] == 1 and state["status"] == "pending"
          and state["next_after_user_id"] == 0, f"{summary} / {state}")

    second = await RR.reconcile_guild_batch(world.bot, world.guild)
    check("startup: the offline role change is reconciled by the re-armed pass",
          second["removed"] == 1 and m2.role_ids() == {KEEP},
          f"{second} / {m2.role_ids()}")


async def test_rearm_never_resets_an_incomplete_scan():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP,))
    world.guild.members.clear()
    for uid in (4001, 4002, 4003):
        world.guild.members[uid] = Member(world.guild, user_id=uid,
                                         roles=(KEEP, CONFLICT_B))

    part = await RR.reconcile_guild_batch(world.bot, world.guild,
                                          batch_size=1, max_actions=1)
    state = await RR.get_reconcile_state(GUILD)
    check("resume: an interrupted scan stays running with its cursor",
          part["status"] == "running" and state["status"] == "running"
          and state["next_after_user_id"] == 4001, f"{part} / {state}")

    summary = await RR.rearm_completed_scans()
    state2 = await RR.get_reconcile_state(GUILD)
    check("resume: the startup re-arm never resets an incomplete scan",
          summary["rearmed"] == 0 and state2["next_after_user_id"] == 4001
          and state2["status"] == "running", f"{summary} / {state2}")

    nxt = await RR.reconcile_guild_batch(world.bot, world.guild,
                                         batch_size=1, max_actions=1)
    check("resume: the scan continues at the member after the cursor",
          nxt["scanned"] == 1 and world.guild.members[4002].role_ids() == {KEEP}
          and CONFLICT_B in world.guild.members[4003].role_ids(),
          f"{nxt} / {[sorted(m.role_ids()) for m in world.guild.members.values()]}")


async def test_startup_rearm_is_idempotent_and_once_per_process():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    await RR.reconcile_guild_batch(world.bot, world.guild)

    first = await RR.rearm_completed_scans()
    second = await RR.rearm_completed_scans()
    check("rearm: a second immediate call arms nothing",
          first["rearmed"] == 1 and second["rearmed"] == 0,
          f"{first} / {second}")

    from cogs.rolereplacement import RoleReplacement

    cog = object.__new__(RoleReplacement)
    cog._rearmed_for_process = False
    await RR.reconcile_guild_batch(world.bot, world.guild)
    await cog.rearm_once()
    armed = (await RR.get_reconcile_state(GUILD))["status"]
    await RR.reconcile_guild_batch(world.bot, world.guild)
    await cog.rearm_once()          # a reconnect must not re-arm again
    after = (await RR.get_reconcile_state(GUILD))["status"]
    check("rearm: the cog arms exactly once per process, not on reconnect",
          armed == "pending" and after == "completed", f"{armed} / {after}")


async def test_rearm_skips_guilds_without_enabled_rules():
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    await RR.reconcile_guild_batch(world.bot, world.guild)
    await RR.set_rule_enabled(GUILD, rule["id"], False)

    state = await RR.get_reconcile_state(GUILD)
    summary = await RR.rearm_completed_scans()
    after = await RR.get_reconcile_state(GUILD)
    check("rearm: a guild with no enabled rule stays idle",
          state["status"] == "idle" and summary["rearmed"] == 0
          and after["status"] == "idle" and after["rules_token"] == "",
          f"{state} / {summary} / {after}")


# ── Existing-member reconciliation: stale configuration ──────────────────

async def test_rule_deleted_mid_batch_stops_every_later_removal():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    world.guild.members.clear()
    members = []
    for uid in (5001, 5002, 5003, 5004):
        m = Member(world.guild, user_id=uid, roles=(KEEP, CONFLICT_B))
        world.guild.members[uid] = m
        members.append(m)
    rule = (await RR.list_rules(GUILD))[0]

    original = members[0].remove_roles

    async def remove_then_delete(*roles, reason=None):
        result = await original(*roles, reason=reason)
        await RR.delete_rule(GUILD, rule["id"])
        return result

    members[0].remove_roles = remove_then_delete
    summary = await RR.reconcile_guild_batch(world.bot, world.guild,
                                             batch_size=10, max_actions=25)
    check("stale rule: the action already in flight completed",
          members[0].role_ids() == {KEEP}, str(members[0].role_ids()))
    check("stale rule: no later removal started after the delete committed",
          all(CONFLICT_B in m.role_ids() for m in members[1:]),
          str([sorted(m.role_ids()) for m in members]))
    state = await RR.get_reconcile_state(GUILD)
    check("stale rule: the superseded cursor is discarded for the new config",
          state["status"] == "idle" and summary["status"] == "invalidated_idle",
          f"{summary} / {state}")


async def test_rule_disabled_mid_batch_stops_every_later_removal():
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    await add_rule(KEEP2, [CONFLICT_D])       # keeps one rule enabled
    world = World(held=(KEEP, CONFLICT_B))
    world.guild.members.clear()
    members = []
    for uid in (5101, 5102, 5103):
        m = Member(world.guild, user_id=uid, roles=(KEEP, CONFLICT_B))
        world.guild.members[uid] = m
        members.append(m)

    original = members[0].remove_roles

    async def remove_then_disable(*roles, reason=None):
        result = await original(*roles, reason=reason)
        await RR.set_rule_enabled(GUILD, rule["id"], False)
        return result

    members[0].remove_roles = remove_then_disable
    summary = await RR.reconcile_guild_batch(world.bot, world.guild,
                                             batch_size=10, max_actions=25)
    state = await RR.get_reconcile_state(GUILD)
    check("stale rule: disabling the rule stops later removals",
          members[0].role_ids() == {KEEP}
          and all(CONFLICT_B in m.role_ids() for m in members[1:]),
          str([sorted(m.role_ids()) for m in members]))
    check("stale rule: the cursor is reset for the remaining configuration",
          state["status"] == "pending" and state["next_after_user_id"] == 0,
          f"{summary} / {state}")


async def test_config_change_committed_by_another_process_stops_the_batch():
    """The guard must read COMMITTED database state, not in-process memory.

    The dashboard is a separate process from the bot, so the change is made the
    way the Flask side makes it: a plain sqlite3 connection, ``BEGIN IMMEDIATE``
    over the rule rows plus the reconcile-state token, then a commit.
    """
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    world.guild.members.clear()
    members = []
    for uid in (5201, 5202, 5203):
        m = Member(world.guild, user_id=uid, roles=(KEEP, CONFLICT_B))
        world.guild.members[uid] = m
        members.append(m)
    rule = (await RR.list_rules(GUILD))[0]

    def dashboard_commit_delete():
        import sqlite3 as _sqlite
        db = _sqlite.connect(DB_FILE)
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM role_replacement_conflicts "
                       "WHERE guild_id=? AND rule_id=?", (GUILD, rule["id"]))
            db.execute("DELETE FROM role_replacement_rules WHERE id=? AND guild_id=?",
                       (rule["id"], GUILD))
            db.execute("UPDATE role_replacement_reconcile_state SET rules_token='', "
                       "next_after_user_id=0, status='idle', updated_at=? "
                       "WHERE guild_id=?", ("2026-01-01T00:00:00+00:00", GUILD))
            db.commit()
        finally:
            db.close()

    original = members[0].remove_roles

    async def remove_then_external_commit(*roles, reason=None):
        result = await original(*roles, reason=reason)
        dashboard_commit_delete()
        return result

    members[0].remove_roles = remove_then_external_commit
    await RR.reconcile_guild_batch(world.bot, world.guild,
                                   batch_size=10, max_actions=25)
    check("cross-process: the committed change from another process stopped the batch",
          members[0].role_ids() == {KEEP}
          and all(CONFLICT_B in m.role_ids() for m in members[1:]),
          str([sorted(m.role_ids()) for m in members]))
    check("cross-process: the in-memory rule set was not trusted",
          await RR.list_rules(GUILD) == [])


def dashboard_commit_delete(rule_id, guild_id=GUILD):
    """Exactly what the Flask process commits, from another connection."""
    import sqlite3 as _sqlite
    db = _sqlite.connect(DB_FILE)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM role_replacement_conflicts "
                   "WHERE guild_id=? AND rule_id=?", (guild_id, rule_id))
        db.execute("DELETE FROM role_replacement_rules WHERE id=? AND guild_id=?",
                   (rule_id, guild_id))
        db.execute("UPDATE role_replacement_reconcile_state SET rules_token='', "
                   "next_after_user_id=0, status='idle', updated_at=? "
                   "WHERE guild_id=?", ("2026-01-01T00:00:00+00:00", guild_id))
        db.commit()
    finally:
        db.close()


async def test_config_change_between_the_guard_and_the_discord_call():
    """The bounded in-flight action: the guard passed, the change landed, the
    removal still went out — and it is REPORTED, and nothing follows it."""
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    world.guild.members.clear()
    members = []
    for uid in (9201, 9202, 9203):
        m = Member(world.guild, user_id=uid, roles=(KEEP, CONFLICT_B))
        world.guild.members[uid] = m
        members.append(m)
    rule = (await RR.list_rules(GUILD))[0]

    real = RR._committed_config_verdict
    calls = {"guard": 0}

    async def guard_then_dashboard_commit(*args, **kwargs):
        verdict = await real(*args, **kwargs)
        calls["guard"] += 1
        if calls["guard"] == 1:
            # Interleave: the guard already returned "go", and the dashboard
            # commits the rule deletion BEFORE the Discord request is issued.
            dashboard_commit_delete(rule["id"])
        return verdict

    RR._committed_config_verdict = guard_then_dashboard_commit
    try:
        summary = await RR.reconcile_guild_batch(world.bot, world.guild,
                                                 batch_size=10)
    finally:
        RR._committed_config_verdict = real

    check("in-flight: the authorized action completed (bounded, not cancelled)",
          members[0].role_ids() == {KEEP}, str(members[0].role_ids()))
    check("in-flight: the change is detected and counted, not hidden",
          summary.get("config_changed_in_flight") == 1, str(summary))
    check("in-flight: no later removal started under the old token",
          all(CONFLICT_B in m.role_ids() for m in members[1:]),
          str([sorted(m.role_ids()) for m in members]))
    check("in-flight: the batch stops and the superseded cursor is discarded",
          summary["status"] == "invalidated_idle", str(summary))


async def test_only_one_already_authorized_removal_per_guild():
    """A second removal in the same guild waits for the in-flight one, so a
    configuration change can only ever leave ONE authorized action behind."""
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP,))
    world.guild.members.clear()
    in_flight = Member(world.guild, user_id=9301, roles=(KEEP, CONFLICT_B))
    waiting = Member(world.guild, user_id=9302, roles=(KEEP, CONFLICT_B))
    world.guild.members[9301] = in_flight
    world.guild.members[9302] = waiting
    await RR._record_pending(GUILD, waiting.id, CONFLICT_B,
                             rule_id=rule["id"], error="transient")

    real = RR._committed_config_verdict
    guard_calls = []

    async def recording_guard(*args, **kwargs):
        guard_calls.append(kwargs.get("rule_id"))
        return await real(*args, **kwargs)

    RR._committed_config_verdict = recording_guard
    try:
        gate = RR._guild_removal_gate(GUILD)
        async with gate:                    # stands in for an in-flight action
            retry = asyncio.create_task(RR.retry_pending(world.bot))
            # Let the retry path get all the way to (and wait on) the gate: it
            # fetches the member first, then decides, then blocks on the gate.
            # The sleeps are real time because aiosqlite completes on worker
            # threads; the loop condition is the deterministic signal (the
            # member was fetched), never a fixed number of turns.
            for _ in range(400):
                if waiting.fetch_count >= 1:
                    break
                await asyncio.sleep(0.01)
            for _ in range(50):
                if retry.done():
                    break
                await asyncio.sleep(0.01)
            blocked = (waiting.fetch_count >= 1 and guard_calls == []
                       and not retry.done())
            dashboard_commit_delete(rule["id"])
        out = await retry
    finally:
        RR._committed_config_verdict = real

    check("gate: a second removal in the same guild cannot pass the guard "
          "while one is in flight", blocked,
          f"fetch_count={waiting.fetch_count} guard_calls={guard_calls}")
    check("gate: once the window is free it re-checks and is refused",
          out["removed"] == 0 and CONFLICT_B in waiting.role_ids()
          and len(guard_calls) == 1,
          f"{out} / {waiting.role_ids()} / {guard_calls}")


# ── Existing-member reconciliation: discovery, bounds, idempotency ───────

async def test_production_fetch_members_path_pages_and_includes_uncached_members():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    guild = PageGuild()
    bot = Bot(guild)
    cached_target = guild.cached(Member(guild, user_id=6001,
                                        roles=(KEEP, CONFLICT_B)))
    uncached_target = guild.uncached(Member(guild, user_id=6002,
                                            roles=(KEEP, CONFLICT_B)))
    for uid in range(6003, 6113):                  # 110 unrelated members
        guild.cached(Member(guild, user_id=uid, roles=()))

    first = await RR.reconcile_guild_batch(bot, guild, batch_size=100)
    check("discovery: one bounded page is fetched through fetch_members",
          len(guild.fetch_calls) == 1
          and guild.fetch_calls[0] == (100, 0)
          and first["scanned"] == 100, f"{guild.fetch_calls} / {first}")
    check("discovery: a member absent from the cache is still reconciled",
          6002 not in guild.members and uncached_target.role_ids() == {KEEP},
          str(uncached_target.role_ids()))
    check("discovery: a cached member is reconciled", cached_target.role_ids() == {KEEP})

    second = await RR.reconcile_guild_batch(bot, guild, batch_size=100)
    state = await RR.get_reconcile_state(GUILD)
    check("discovery: the next page continues after the last member of page one",
          guild.fetch_calls[-1] == (100, 6100)
          and second["scanned"] == 12 and state["status"] == "completed",
          f"{guild.fetch_calls} / {second} / {state}")


async def test_transient_member_fetch_failure_does_not_advance_the_cursor():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    guild = PageGuild()
    bot = Bot(guild)
    for uid in (6201, 6202, 6203):
        guild.cached(Member(guild, user_id=uid, roles=(KEEP, CONFLICT_B)))
    guild.fail_from_page = 0          # the very first page fails
    first = await RR.reconcile_guild_batch(bot, guild, batch_size=1)
    state = await RR.get_reconcile_state(GUILD)
    check("discovery: a failed page is reported, not swallowed",
          first["status"] == "fetch_failed" and first["ran"] is False, str(first))
    check("discovery: a failed page never advances the cursor",
          state["next_after_user_id"] == 0, str(state))
    guild.fail_from_page = None
    second = await RR.reconcile_guild_batch(bot, guild, batch_size=1)
    check("discovery: the retry of that page processes the same member",
          second["scanned"] == 1 and guild.members[6201].role_ids() == {KEEP},
          str(second))


async def test_page_size_and_action_cap_bound_each_tick_without_skipping():
    await reset_database()
    check("bounds: the discovery page is 250 members",
          RR.RECONCILE_PAGE_SIZE == 250, str(RR.RECONCILE_PAGE_SIZE))
    check("bounds: at most 25 removals are attempted per tick",
          RR.RECONCILE_MAX_ACTIONS == 25, str(RR.RECONCILE_MAX_ACTIONS))

    await add_rule(KEEP, [CONFLICT_B])
    guild = PageGuild()
    bot = Bot(guild)
    targets = []
    for uid in range(7001, 7031):                  # 30 members, all qualifying
        m = guild.cached(Member(guild, user_id=uid, roles=(KEEP, CONFLICT_B)))
        targets.append(m)

    first = await RR.reconcile_guild_batch(bot, guild)
    state = await RR.get_reconcile_state(GUILD)
    check("bounds: the tick attempts exactly the capped number of removals",
          first["actions"] == 25 and first["removed"] == 25, str(first))
    check("bounds: the cursor stops on the last FULLY processed member",
          state["status"] == "running" and state["next_after_user_id"] == 7025,
          f"{first} / {state}")
    check("bounds: the interrupted member was not half-processed",
          CONFLICT_B in targets[25].role_ids()
          and all(CONFLICT_B not in m.role_ids() for m in targets[:25]),
          str([sorted(m.role_ids()) for m in targets[:27]]))

    second = await RR.reconcile_guild_batch(bot, guild)
    state = await RR.get_reconcile_state(GUILD)
    check("bounds: the next tick re-evaluates the interrupted member first",
          targets[25].role_ids() == {KEEP} and second["scanned"] == 5
          and state["status"] == "completed", f"{second} / {state}")


async def test_repeated_reconciled_scans_are_idempotent():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    world.guild.members.clear()
    for uid in (7201, 7202):
        world.guild.members[uid] = Member(world.guild, user_id=uid,
                                         roles=(KEEP, CONFLICT_B))
    await RR.reconcile_guild_batch(world.bot, world.guild)
    roles_before = {uid: sorted(m.role_ids())
                    for uid, m in world.guild.members.items()}

    await RR.rearm_completed_scans()
    again = await RR.reconcile_guild_batch(world.bot, world.guild)
    check("idempotency: a re-armed pass of a compliant guild changes nothing",
          again["status"] == "completed" and again["removed"] == 0
          and again["actions"] == 0
          and roles_before == {uid: sorted(m.role_ids())
                               for uid, m in world.guild.members.items()},
          str(again))
    check("idempotency: no retry rows are left behind", pending_rows() == [])


async def test_cancellation_mid_batch_leaves_a_safe_resumable_state():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    world.guild.members.clear()
    members = []
    for uid in (9101, 9102, 9103):
        m = Member(world.guild, user_id=uid, roles=(KEEP, CONFLICT_B))
        world.guild.members[uid] = m
        members.append(m)

    async def cancel_here():
        raise asyncio.CancelledError()

    members[1].on_fetch = cancel_here
    cancelled = False
    try:
        await RR.reconcile_guild_batch(world.bot, world.guild, batch_size=10)
    except asyncio.CancelledError:
        cancelled = True
    check("cancellation: shutdown is not swallowed by the batch",
          cancelled is True)
    state = await RR.get_reconcile_state(GUILD)
    check("cancellation: at most the current page is lost, never the scan",
          state["status"] == "running" and state["next_after_user_id"] == 0,
          str(state))
    check("cancellation: the member in flight keeps its role",
          CONFLICT_B in members[1].role_ids(), str(members[1].role_ids()))
    check("cancellation: nothing half-recorded is left behind",
          pending_rows() == [], str(pending_rows()))

    members[1].on_fetch = None
    resumed = await RR.reconcile_guild_batch(world.bot, world.guild, batch_size=10)
    check("cancellation: the resumed pass completes without duplicating work",
          resumed["status"] == "completed"
          and all(m.role_ids() == {KEEP} for m in members), f"{resumed}")


async def test_completed_guilds_are_not_re_entered_by_the_sweep():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    await RR.reconcile_guild_batch(world.bot, world.guild)

    check("pre-check: a completed guild is not a scan candidate",
          await RR.guilds_needing_reconcile() == [],
          str(await RR.guilds_needing_reconcile()))
    sweep = await RR.reconcile_pending_guilds(world.bot)
    check("pre-check: the sweep performs no scan work for it",
          sweep["batches_ran"] == 0 and sweep["guilds_checked"] == 0, str(sweep))

    rule = (await RR.list_rules(GUILD))[0]
    await RR.save_rule(GUILD, KEEP, [CONFLICT_B, CONFLICT_C], rule_id=rule["id"])
    check("pre-check: a configuration change makes it a candidate again",
          await RR.guilds_needing_reconcile() == [GUILD],
          str(await RR.guilds_needing_reconcile()))

    # Two qualifying members scanned one at a time: the second pass leaves the
    # scan genuinely interrupted, which must stay a candidate.
    for uid in (7301, 7302):
        world.guild.members[uid] = Member(world.guild, user_id=uid,
                                         roles=(KEEP, CONFLICT_B))
    partial = await RR.reconcile_guild_batch(world.bot, world.guild, batch_size=1)
    check("pre-check: an interrupted scan stays a candidate",
          partial["status"] == "running"
          and await RR.guilds_needing_reconcile() == [GUILD],
          f"{partial} / {await RR.guilds_needing_reconcile()}")


async def test_action_cap_interrupting_a_member_keeps_its_other_conflicts():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B, CONFLICT_C])
    guild = PageGuild()
    bot = Bot(guild)
    member = guild.cached(Member(guild, user_id=7401,
                                 roles=(KEEP, CONFLICT_B, CONFLICT_C)))
    guild.cached(Member(guild, user_id=7402, roles=(KEEP,)))

    first = await RR.reconcile_guild_batch(bot, guild, max_actions=1)
    state = await RR.get_reconcile_state(GUILD)
    check("cap: exactly one of the member's conflicts was removed",
          len(member.role_ids() & {CONFLICT_B, CONFLICT_C}) == 1
          and first["actions"] == 1 and first["removed"] == 1, str(first))
    check("cap: an interrupted member does not advance the cursor",
          state["next_after_user_id"] == 0 and state["status"] == "running",
          f"{first} / {state}")

    second = await RR.reconcile_guild_batch(bot, guild, max_actions=1)
    check("cap: the next tick removes the member's remaining conflict",
          member.role_ids() == {KEEP} and second["removed"] == 1, str(second))


# ── Scan liveness: a member whose conflicts cannot be removed ────────────
#
# The reported failure: 25+ conflicts on ONE member, the first ones
# non-removable, so the per-tick budget was spent before the removable ones and
# the cursor never advanced - the guild's scan stopped silently, and every later
# member was never even looked at. These three arrangements pin the fix from
# three directions: blocked, permanently failing, and "nothing removable at all".

async def test_blocked_conflicts_do_not_stall_the_scan_or_starve_removable_ones():
    await reset_database()
    guild = PageGuild()
    bot = Bot(guild)
    # Above the bot's own top role (position 50): hierarchy refuses removal.
    blocked = [guild.add_role(5000 + i, position=60 + i).id for i in range(25)]
    removable = [guild.add_role(6000 + i, position=5).id for i in range(3)]
    first = guild.cached(Member(guild, user_id=7601,
                                roles=[KEEP] + blocked + removable))
    later = guild.cached(Member(guild, user_id=7602, roles=[KEEP, removable[0]]))
    await add_rule(KEEP, blocked + removable)

    ticks = []
    for _ in range(6):
        ticks.append(await RR.reconcile_guild_batch(bot, guild))
        if ticks[-1]["status"] == "completed":
            break
    state = await RR.get_reconcile_state(GUILD)

    check("stall(blocked): the scan is not stuck on the blocked member",
          state["status"] == "completed",
          f"{[t['status'] for t in ticks]} / {state}")
    check("stall(blocked): the member's removable conflicts were removed",
          not (first.role_ids() & set(removable)), str(sorted(first.role_ids())))
    check("stall(blocked): the later member was evaluated and cleaned",
          later.role_ids() == {KEEP}, str(sorted(later.role_ids())))
    check("stall(blocked): the blocked conflicts are still held, never removed",
          set(blocked) <= first.role_ids())
    check("stall(blocked): every blocked conflict is a durable retry obligation",
          len(pending_rows()) == len(blocked), str(len(pending_rows())))
    check("stall(blocked): a non-removable conflict never reaches Discord",
          len(first.remove_calls) == len(removable), str(first.remove_calls))
    check("stall(blocked): the per-tick budget is never exceeded",
          all(t["actions"] <= RR.RECONCILE_MAX_ACTIONS for t in ticks),
          str([t["actions"] for t in ticks]))
    passes = sum(1 for t in ticks if t["scanned"])
    read_bound = passes + 2 * len(removable)
    check("stall(blocked): member reads track removals, not the 25 blocked "
          "conflicts (one shared read per pass + decide/confirm per removal)",
          first.fetch_count <= read_bound,
          f"fetch_count={first.fetch_count} bound={read_bound}")


async def test_failing_removals_do_not_stall_the_scan_and_stay_retryable():
    await reset_database()
    guild = PageGuild()
    bot = Bot(guild)
    conflicts = [guild.add_role(6100 + i, position=5).id for i in range(30)]
    first = guild.cached(Member(guild, user_id=7701, roles=[KEEP] + conflicts,
                                fail_remove=True))
    later = guild.cached(Member(guild, user_id=7702, roles=[KEEP, conflicts[0]]))
    await add_rule(KEEP, conflicts)

    ticks = []
    for _ in range(6):
        ticks.append(await RR.reconcile_guild_batch(bot, guild))
        if ticks[-1]["status"] == "completed":
            break
    state = await RR.get_reconcile_state(GUILD)

    check("stall(failing): a permanently failing removal does not pin the cursor",
          state["status"] == "completed" and later.role_ids() == {KEEP},
          f"{[t['status'] for t in ticks]} / {state} / {sorted(later.role_ids())}")
    check("stall(failing): the later member is reached after the failing one",
          later.role_ids() == {KEEP} and state["next_after_user_id"] == 7702,
          f"{sorted(later.role_ids())} / {state}")
    check("stall(failing): each failure is recorded exactly once per conflict",
          len(pending_rows()) == len(conflicts), str(len(pending_rows())))
    check("stall(failing): every removed-role attempt stayed inside the budget",
          all(t["actions"] <= RR.RECONCILE_MAX_ACTIONS for t in ticks),
          str([t["actions"] for t in ticks]))

    # The obligation is not lost: once the failure is gone the retry sweep
    # resolves all of it without the scan ever re-attempting it.
    first.fail_remove = False
    out = await RR.retry_pending(bot)
    check("stall(failing): the recorded obligations are retried and resolved",
          out["removed"] == len(conflicts) and first.role_ids() == {KEEP}
          and pending_rows() == [], f"{out} / {sorted(first.role_ids())}")


async def test_more_non_actionable_conflicts_than_the_budget_still_completes():
    await reset_database()
    guild = PageGuild()
    bot = Bot(guild)
    blocked = [guild.add_role(5200 + i, position=60 + i).id for i in range(30)]
    first = guild.cached(Member(guild, user_id=7801, roles=[KEEP] + blocked))
    later = guild.cached(Member(guild, user_id=7802, roles=[KEEP, CONFLICT_B]))
    await add_rule(KEEP, blocked + [CONFLICT_B])

    ticks = []
    for _ in range(6):
        ticks.append(await RR.reconcile_guild_batch(bot, guild))
        if ticks[-1]["status"] == "completed":
            break
    state = await RR.get_reconcile_state(GUILD)

    check("stall(none removable): a member with only blocked conflicts finishes",
          state["status"] == "completed" and state["next_after_user_id"] == 7802,
          f"{[t['status'] for t in ticks]} / {state}")
    check("stall(none removable): the later member is still processed",
          later.role_ids() == {KEEP}, str(sorted(later.role_ids())))
    check("stall(none removable): nothing reached Discord for the blocked member",
          first.remove_calls == [] and len(pending_rows()) == len(blocked),
          f"{first.remove_calls} / {len(pending_rows())}")
    check("stall(none removable): already-recorded obligations are deferred",
          sum(t["deferred"] for t in ticks) >= len(blocked) - RR.RECONCILE_MAX_ACTIONS,
          str([t["deferred"] for t in ticks]))


async def test_legitimately_kept_conflicts_do_not_stall_the_scan():
    """The other non-removable arrangement: ownership keeps every conflict, so
    nothing is ever removed - and nothing may be charged for checking either."""
    await reset_database()
    guild = PageGuild()
    bot = Bot(guild)
    conflicts = [guild.add_role(6300 + i, position=5).id for i in range(26)]
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    for role_id in conflicts:
        db_exec("INSERT INTO timed_holdings (guild_id,user_id,item_name,"
                "item_type,quantity,role_id,expires_at) VALUES (?,?,?,?,1,?,?)",
                (GUILD, USER, "Timed", "role", role_id, future))
    first = guild.cached(Member(guild, user_id=USER, roles=[KEEP] + conflicts))
    later = guild.cached(Member(guild, user_id=8301, roles=[KEEP, conflicts[0]]))
    await add_rule(KEEP, conflicts)

    ticks = []
    for _ in range(6):
        ticks.append(await RR.reconcile_guild_batch(bot, guild))
        if ticks[-1]["status"] == "completed":
            break
    state = await RR.get_reconcile_state(GUILD)

    check("stall(kept): a member whose conflicts are all owned finishes at once",
          len(ticks) == 1 and ticks[0]["status"] == "completed",
          f"{[t['status'] for t in ticks]} / {state}")
    check("stall(kept): the later member is processed in the same pass",
          later.role_ids() == {KEEP} and state["next_after_user_id"] == 8301,
          f"{sorted(later.role_ids())} / {state}")
    check("stall(kept): owned conflicts are never handed to Discord or retried",
          first.remove_calls == [] and pending_rows() == []
          and set(conflicts) <= first.role_ids(),
          f"{first.remove_calls} / {len(pending_rows())}")
    check("stall(kept): only the real removal was charged to the budget",
          ticks[0]["actions"] == 1, str(ticks[0]))
    check("stall(kept): 26 conflicts cost ONE authoritative member read, "
          "not one per conflict",
          first.fetch_count == 1, f"fetch_count={first.fetch_count}")


# ── D3: authoritative member reads are bounded per member, not per conflict ──

async def _kept_member_fetch_count(conflict_count):
    """Scan one member whose conflicts are ALL legitimately owned."""
    await reset_database()
    guild = PageGuild()
    bot = Bot(guild)
    conflicts = [guild.add_role(6500 + i, position=5).id
                 for i in range(conflict_count)]
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    for role_id in conflicts:
        db_exec("INSERT INTO timed_holdings (guild_id,user_id,item_name,"
                "item_type,quantity,role_id,expires_at) VALUES (?,?,?,?,1,?,?)",
                (GUILD, USER, "Timed", "role", role_id, future))
    member = guild.cached(Member(guild, user_id=USER, roles=[KEEP] + conflicts))
    await add_rule(KEEP, conflicts)
    ticks = 0
    while ticks < 6:
        ticks += 1
        if (await RR.reconcile_guild_batch(bot, guild))["status"] == "completed":
            break
    state = await RR.get_reconcile_state(GUILD)
    return member, state, ticks, len(conflicts)


async def test_kept_conflicts_cost_a_bounded_number_of_member_reads():
    """The member-read cost must not scale with the number of conflicts held."""
    small, small_state, small_ticks, _ = await _kept_member_fetch_count(26)
    large, large_state, large_ticks, _ = await _kept_member_fetch_count(45)

    check("reads: 26 owned conflicts cost one member read",
          small.fetch_count == 1 and small_state["status"] == "completed",
          f"fetch_count={small.fetch_count} / {small_state}")
    check("reads: 45 owned conflicts still cost one member read (no per-conflict "
          "API request)",
          large.fetch_count == 1 and large_state["status"] == "completed",
          f"fetch_count={large.fetch_count} / {large_state}")
    check("reads: neither size issued a Discord removal",
          small.remove_calls == [] and large.remove_calls == [],
          f"{small.remove_calls} / {large.remove_calls}")


async def test_a_later_member_is_read_and_processed_after_a_kept_heavy_member():
    await reset_database()
    guild = PageGuild()
    bot = Bot(guild)
    conflicts = [guild.add_role(6600 + i, position=5).id for i in range(30)]
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    for role_id in conflicts:
        db_exec("INSERT INTO timed_holdings (guild_id,user_id,item_name,"
                "item_type,quantity,role_id,expires_at) VALUES (?,?,?,?,1,?,?)",
                (GUILD, USER, "Timed", "role", role_id, future))
    first = guild.cached(Member(guild, user_id=USER, roles=[KEEP] + conflicts))
    later = guild.cached(Member(guild, user_id=8401, roles=[KEEP, conflicts[0]]))
    await add_rule(KEEP, conflicts)

    ticks = 0
    while ticks < 6:
        ticks += 1
        if (await RR.reconcile_guild_batch(bot, guild))["status"] == "completed":
            break
    state = await RR.get_reconcile_state(GUILD)

    check("reads: the kept-heavy member finishes in one pass",
          ticks == 1 and state["status"] == "completed"
          and state["next_after_user_id"] == 8401, f"{ticks} / {state}")
    check("reads: the following member is read and cleaned in that pass",
          later.role_ids() == {KEEP} and later.fetch_count >= 1,
          f"{sorted(later.role_ids())} / fetch_count={later.fetch_count}")
    check("reads: the kept member cost one read and no Discord call",
          first.fetch_count == 1 and first.remove_calls == [],
          f"fetch_count={first.fetch_count} / {first.remove_calls}")


async def test_the_removal_decision_still_rereads_the_member_under_the_slot_lock():
    """A shared read must never be enough to remove something.

    The member is read once to classify (no entitlement yet), then an equip
    records its entitlement before the removal path re-reads. If the removal
    were decided on the shared read, the just-equipped role would be stripped.
    """
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B, CONFLICT_C])
    guild = PageGuild()
    bot = Bot(guild)
    member = guild.cached(Member(guild, user_id=USER,
                                 roles=[KEEP, CONFLICT_B, CONFLICT_C]))

    reads = {"n": 0}

    async def equip_on_the_second_read():
        reads["n"] += 1
        if reads["n"] == 1:
            # Keep the hook armed: the equip lands on the NEXT read, i.e. the
            # one the removal path takes inside the slot lock.
            member.on_fetch = equip_on_the_second_read
            return
        db_exec("INSERT INTO inventory_items (guild_id,user_id,item_name,"
                "item_type,quantity,metadata,source) VALUES (?,?,?,?,1,?,?)",
                (GUILD, USER, "Flame", "role",
                 json.dumps({"role_id": CONFLICT_B}), "shop"))
        db_exec("INSERT INTO equipped_roles (guild_id,user_id,item_name,"
                "role_id,entry_key) VALUES (?,?,?,?,NULL)",
                (GUILD, USER, "Flame", CONFLICT_B))

    member.on_fetch = equip_on_the_second_read
    summary = await RR.reconcile_guild_batch(bot, guild)

    check("race: the role equipped after the shared read is NOT removed",
          CONFLICT_B in member.role_ids(), str(sorted(member.role_ids())))
    check("race: the other conflict was still removed in the same pass",
          summary["removed"] == 1 and CONFLICT_C not in member.role_ids(),
          f"{summary} / {sorted(member.role_ids())}")
    check("race: the removal decision re-read the member (shared read was not "
          "trusted)",
          reads["n"] == 2 and member.fetch_count >= 2,
          f"hook_reads={reads['n']} fetch_count={member.fetch_count}")
    check("race: only the removal that passed the fresh gate reached Discord",
          member.remove_calls == [[CONFLICT_C]], str(member.remove_calls))


# ── Sweep reporting: the bounded in-flight action reaches the production log ──

class _MultiGuildBot:
    """A bot double holding several guilds (the sweep iterates them)."""

    def __init__(self, guilds):
        self._by_id = {int(g.id): g for g in guilds}

    def get_guild(self, guild_id):
        return self._by_id.get(int(guild_id))


async def _two_configured_guilds():
    await reset_database()
    worlds = {}
    rule_ids = {}
    for guild_id in (GUILD, GUILD + 10):
        world = World(held=(KEEP, CONFLICT_B), guild_id=guild_id)
        rule = await add_rule(KEEP, [CONFLICT_B], guild_id=guild_id)
        worlds[guild_id] = world
        rule_ids[guild_id] = rule["id"]
    bot = _MultiGuildBot([w.guild for w in worlds.values()])
    return bot, worlds, rule_ids


def _interleave_dashboard_delete(rule_ids):
    """Patch the guard so the dashboard commits the deletion right after it
    returns "go", for EVERY guild - i.e. one bounded in-flight action each."""
    real = RR._committed_config_verdict
    fired = set()

    async def guard_then_commit(guild_id, **kwargs):
        verdict = await real(guild_id, **kwargs)
        gid = int(guild_id)
        if verdict is None and gid not in fired:
            fired.add(gid)
            dashboard_commit_delete(rule_ids[gid], gid)
        return verdict

    RR._committed_config_verdict = guard_then_commit
    return real, fired


async def test_sweep_aggregates_the_in_flight_config_change_counter():
    bot, worlds, rule_ids = await _two_configured_guilds()
    real, fired = _interleave_dashboard_delete(rule_ids)
    try:
        totals = await RR.reconcile_pending_guilds(bot)
    finally:
        RR._committed_config_verdict = real

    check("sweep: both guilds hit the bounded in-flight race",
          fired == set(rule_ids), str(fired))
    check("sweep: the counter is aggregated across batches, not dropped",
          totals.get("config_changed_in_flight") == 2, str(totals))
    check("sweep: both batches really ran and removed the in-flight role",
          totals.get("batches_ran") == 2 and totals.get("removed") == 2
          and all(w.member.role_ids() == {KEEP} for w in worlds.values()),
          f"{totals} / {[sorted(w.member.role_ids()) for w in worlds.values()]}")


async def test_sweep_log_reports_the_aggregated_in_flight_counter():
    from cogs.rolereplacement import RoleReplacement

    bot, worlds, rule_ids = await _two_configured_guilds()
    cog = object.__new__(RoleReplacement)
    cog._rearmed_for_process = True      # the startup re-arm is covered elsewhere
    cog.bot = bot
    real, _fired = _interleave_dashboard_delete(rule_ids)
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            await RoleReplacement.reconcile_loop.coro(cog)
    finally:
        RR._committed_config_verdict = real

    printed = buffer.getvalue()
    check("sweep log: the production sweep line is emitted at all",
          "[ROLE REPLACEMENT] reconcile sweep:" in printed, printed)
    check("sweep log: the in-flight counter is in the reported summary",
          "config_changed_in_flight': 2" in printed, printed)


async def test_retry_rechecks_the_committed_config_right_before_removing():
    await reset_database()
    rule = await add_rule(KEEP, [CONFLICT_B])
    world = World(held=(KEEP, CONFLICT_B))
    member = world.member
    await RR._record_pending(GUILD, member.id, CONFLICT_B, rule_id=rule["id"],
                             error="transient Discord failure")

    async def disable_after_the_justification_read():
        # Runs on the first authoritative member read, i.e. AFTER the retry
        # justification check and BEFORE remove_roles.
        await RR.set_rule_enabled(GUILD, rule["id"], False)

    member.on_fetch = disable_after_the_justification_read
    out = await RR.retry_pending(world.bot)
    check("retry guard: a rule disabled between justification and removal "
          "stops the removal",
          CONFLICT_B in member.role_ids() and out["removed"] == 0, str(out))
    check("retry guard: the row is retired, not retried forever",
          out["cleared"] == 1 and pending_rows() == [], str(out))


# ── Retry queue: fairness, backoff, orphan handling ─────────────────────

async def test_retry_fairness_with_more_than_two_hundred_pending_rows():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    rule_id = (await RR.list_rules(GUILD))[0]["id"]
    world = World(held=(KEEP, CONFLICT_B))
    world.guild.members.clear()

    # 210 rows for a guild this bot cannot resolve at all. Absence is NOT
    # authoritative here (the bot double has no fetch_guild), so they stay
    # pending and are the classic head-of-line block.
    for i in range(210):
        await RR._record_pending(GUILD + 7, 900000 + i, CONFLICT_B,
                                 rule_id=None, error="guild unreachable")
    # Five rows in our own guild that a retry can genuinely resolve.
    for i in range(5):
        uid = 8001 + i
        world.guild.members[uid] = Member(world.guild, user_id=uid,
                                         roles=(KEEP, CONFLICT_B))
        await RR._record_pending(GUILD, uid, CONFLICT_B, rule_id=rule_id,
                                 error="transient Discord failure")

    RR._RETRY_WINDOW_OFFSET = 0
    first = await RR.retry_pending(world.bot, limit=200)
    resolved = sum(1 for i in range(5)
                   if CONFLICT_B not in world.guild.members[8001 + i].role_ids())
    check("fairness: the first window is consumed by the unreachable guild",
          resolved == 0 and first["checked"] == 200 and first["pending"] == 200,
          f"{first} / resolved={resolved}")

    second = await RR.retry_pending(world.bot, limit=200)
    resolved = sum(1 for i in range(5)
                   if CONFLICT_B not in world.guild.members[8001 + i].role_ids())
    check("fairness: the next window reaches the five real rows",
          resolved == 5 and second["removed"] == 5, f"{second} / resolved={resolved}")
    check("fairness: the unreachable guild's obligations were kept",
          len(pending_rows()) == 210, str(len(pending_rows())))
    RR._RETRY_WINDOW_OFFSET = 0


async def test_retry_backoff_uses_attempts_and_updated_at():
    now = datetime.now(timezone.utc)
    delays = [RR.retry_delay(n) for n in (1, 2, 3, 4, 5, 6, 12)]
    check("backoff: attempts 1-2 are retried on the next sweep",
          delays[0] == 0 and delays[1] == 0, str(delays))
    check("backoff: the third failure waits 10 minutes, then doubles",
          delays[2] == 600 and delays[3] == 1200 and delays[4] == 2400
          and delays[5] == 4800, str(delays))
    check("backoff: the delay is capped at 6 hours",
          delays[6] == RR.RETRY_MAX_DELAY_SECONDS == 21600, str(delays))

    def row(attempts, age_minutes):
        stamp = (now - timedelta(minutes=age_minutes)).isoformat()
        return {"attempts": attempts, "updated_at": stamp}

    check("backoff: a row inside its window is not due",
          RR.retry_due(row(3, 2), now) is False)
    check("backoff: a row past its window is due",
          RR.retry_due(row(3, 15), now) is True)
    check("backoff: a six-failure row waits 80 minutes",
          RR.retry_due(row(6, 20), now) is False
          and RR.retry_due(row(6, 90), now) is True)
    check("backoff: a capped row waits hours, not days",
          RR.retry_due(row(12, 120), now) is False
          and RR.retry_due(row(12, 400), now) is True)
    check("backoff: an unreadable timestamp never postpones a retry",
          RR.retry_due({"attempts": 9, "updated_at": "not-a-time"}, now) is True)

    # End to end: a waiting row is skipped, then attempted once it is due.
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    rule_id = (await RR.list_rules(GUILD))[0]["id"]
    world = World(held=(KEEP,))
    world.guild.members.clear()
    uid = 8101
    member = Member(world.guild, user_id=uid, roles=(KEEP, CONFLICT_B))
    world.guild.members[uid] = member
    execute("INSERT INTO role_replacement_pending (guild_id,user_id,role_id,"
            "rule_id,attempts,last_error,created_at,updated_at) "
            "VALUES (?,?,?,?,3,'permissions',?,?)",
            (GUILD, uid, CONFLICT_B, rule_id,
             (now - timedelta(minutes=2)).isoformat(),
             (now - timedelta(minutes=2)).isoformat()))
    skipped = await RR.retry_pending(world.bot)
    check("backoff: a row inside its backoff window is left alone",
          skipped["waiting"] == 1 and skipped["removed"] == 0
          and CONFLICT_B in member.role_ids() and len(pending_rows()) == 1,
          str(skipped))
    execute("UPDATE role_replacement_pending SET updated_at=? WHERE user_id=?",
            ((now - timedelta(minutes=15)).isoformat(), uid))
    done = await RR.retry_pending(world.bot)
    check("backoff: once due, the same row is retried and resolves",
          done["removed"] == 1 and member.role_ids() == {KEEP}
          and pending_rows() == [], str(done))


async def test_absent_guild_is_retired_only_on_authoritative_absence():
    await reset_database()
    await add_rule(KEEP, [CONFLICT_B])
    rule_id = (await RR.list_rules(GUILD))[0]["id"]
    world = World(held=(KEEP, CONFLICT_B))
    absent_guild = GUILD + 11

    def seed(uid):
        execute("INSERT INTO role_replacement_pending (guild_id,user_id,role_id,"
                "rule_id,attempts,last_error,created_at,updated_at) "
                "VALUES (?,?,?,?,1,'x',?,?)",
                (absent_guild, uid, CONFLICT_B, rule_id, _iso_now(), _iso_now()))

    def _iso_now():
        return datetime.now(timezone.utc).isoformat()

    # 1. Discord answers 404: the bot is authoritatively not in that guild.
    seed(8301)
    bot = FetchingBot(world.guild, fetch_error=_NotFound())
    retired = await RR.retry_pending(bot)
    check("orphans: a 404 from Discord retires the row",
          retired["retired"] == 1 and pending_rows() == [], str(retired))

    # 2. A 403 "Missing Access" is ambiguous (it is also returned for an access
    #    failure while the bot is still a member), so it proves nothing.
    seed(8303)
    forbidden = await RR.retry_pending(
        FetchingBot(world.guild, fetch_error=_Forbidden()))
    check("orphans: a 403/Forbidden response does NOT retire the row",
          forbidden["retired"] == 0 and len(pending_rows()) == 1,
          str(forbidden))
    execute("DELETE FROM role_replacement_pending")

    # 3. A transient failure proves nothing: the obligation is kept.
    seed(8302)
    bot = FetchingBot(world.guild, fetch_error=RuntimeError("502 Bad Gateway"))
    kept = await RR.retry_pending(bot)
    check("orphans: a transient guild failure keeps the obligation",
          kept["retired"] == 0 and kept["pending"] == 1
          and len(pending_rows()) == 1, str(kept))

    # 4. Not ready yet: absence cannot be established.
    bot = FetchingBot(world.guild, ready=False, fetch_error=_NotFound())
    early = await RR.retry_pending(bot)
    check("orphans: an unready client never establishes absence",
          early["retired"] == 0 and bot.fetch_calls == []
          and len(pending_rows()) == 1
          and world.guild.members != {}, str(early))

    # 5. The guild answers: it is reachable, so the row is not an orphan.
    bot = FetchingBot(world.guild)
    reachable = await RR.retry_pending(bot)
    check("orphans: a reachable guild is never retired as absent",
          reachable["retired"] == 0 and bot.fetch_calls == [absent_guild],
          f"{reachable} / {bot.fetch_calls}")


async def main():
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and asyncio.iscoroutinefunction(value)]
    for test in tests:
        print(f"\n== {test.__name__} ==")
        await test()
    print(f"\nROLE REPLACEMENT RUNTIME: "
          f"{'ALL CHECKS PASSED' if not FAILS else str(len(FAILS)) + ' FAILED'}")
    for name in FAILS:
        print(f"  FAILED: {name}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
