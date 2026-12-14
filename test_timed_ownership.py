"""Timed ownership, Colors, purchase saga and expiry cleanup.

Covers the four behaviours the Shop's new product model depends on:

  1. a permanent and a timed copy of the same name are DIFFERENT records
     (`entry_key`), with independent expiries, and an expired one is invisible
     to every read path before any cleanup has run;
  2. a Color is a category on a role-backed record — permanent or timed by its
     Duration only — and an unrelated role reward never becomes one;
  3. a failed purchase is compensated exactly once (money and stock) and an
     uncertain one is parked instead of guessed at;
  4. expiry removes the Discord role only when nothing else entitles the member
     to it, and the record survives as the retry marker until that succeeded.

Run: python test_timed_ownership.py
     python -m pytest test_timed_ownership.py
"""
import asyncio
import json
import unittest
from pathlib import Path
import io
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from phase1_support import (
    GUILD, USER, execute, rows, reset_database, seed_member, member,
)

from utils import timed_ownership as TO
from utils import equip_engine as EE
from utils.inventory import get_inventory_entries as get_inventory, find_entry, set_quantity
from utils.equip_engine import get_equipped, equip_role
from utils.reward_engine import give_reward
from utils.shop_validation import shop_input, ShopValidationError
from cogs.shop import process_purchase


async def late_deliver_unit(op_id, name, *, guild=None, user=None,
                            item_type="potion", source="shop"):
    """Deliver ONE stackable unit exactly as the Shop does since the purchase
    grant ledger (G fix): the stack increment and the `reward_grants` row
    (`grant_source='shop_purchase'`, `operation_id=op_id`) commit in one
    transaction, and that grant is the only evidence a later compensation may
    take the unit back by. Returns the `inventory_items` snapshot row."""
    guild = GUILD if guild is None else guild
    user = USER if user is None else user
    res = await give_reward(None, guild, user, "item", amount=1,
                            item_name=name, item_type=item_type,
                            source=source, op_id=str(op_id))
    assert res.get("success"), res
    assert res.get("grant_id"), res
    return tuple(res["delivered_inventory"])


# ── fixtures ────────────────────────────────────────────────────────────────

def shop_item(kind="custom", price=0, name="Thing", role_id=None,
              duration_hours=None, multiplier=None, stock=None, enabled=1,
              current=None):
    return execute(
        "INSERT INTO shop_items (guild_id,name,type,price,role_id,duration_hours,"
        "max_stock,current_stock,enabled,required_level,required_role_id,"
        "price_diamonds,xp_boost_multiplier) "
        "VALUES (?,?,?,?,?,?,?,?,?,0,NULL,NULL,?)",
        (GUILD, name, kind, price, role_id, duration_hours, stock,
         stock if current is None else current, enabled, multiplier))


def role_stub(role_id, name="Flame"):
    return SimpleNamespace(id=role_id, name=name, position=1,
                           mention=f"<@&{role_id}>")


def purchase_ctx(granted_role=None, roles_held=()):
    person = member()
    person.roles = list(roles_held)
    person.add_roles = AsyncMock()
    person.remove_roles = AsyncMock()
    known = [granted_role] if granted_role is not None else []

    guild = SimpleNamespace(
        id=GUILD, owner_id=99,
        me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
        get_role=lambda rid: next(
            (r for r in known if r.id == int(rid)), None),
        get_member=lambda uid: person if uid == person.id else None,
        fetch_member=AsyncMock(return_value=person),  # fresh Discord read
    )
    bot = SimpleNamespace(get_guild=lambda gid: guild if gid == GUILD else None)
    itx = SimpleNamespace(
        user=person, guild=guild, client=bot,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(),
                                 is_done=lambda: False),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    return itx, person, bot, guild


def replies(itx):
    return [c.kwargs for c in itx.response.send_message.call_args_list]


def reply_text(itx):
    parts = []
    for kw in replies(itx):
        embed = kw.get("embed")
        if embed is not None:
            parts.append(embed.title or "")
            parts.append(embed.description or "")
            for f in embed.fields:
                parts.append(f"{f.name} {f.value}")
        if kw.get("content"):
            parts.append(str(kw["content"]))
    for call in itx.response.send_message.call_args_list:
        if call.args and isinstance(call.args[0], str):
            parts.append(call.args[0])
    return " \n".join(parts)


def iso_in(hours: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def purge_timed():
    execute("DELETE FROM timed_holdings")
    execute("DELETE FROM inventory_items")
    execute("DELETE FROM equipped_roles")


# ── 1. ownership identity ───────────────────────────────────────────────────

class OwnershipIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        seed_member()
        purge_timed()

    async def test_permanent_and_timed_same_name_are_separate_records(self):
        from utils.inventory import give_item
        await give_item(GUILD, USER, "Golden Key", 2, item_type="shop_custom")
        granted = await TO.grant_timed_product(
            None, GUILD, USER, item_name="Golden Key", duration_hours=8,
            item_type="shop_custom")
        self.assertTrue(granted["success"])
        self.assertTrue(granted["entry_key"].startswith("h:"))

        entries = await get_inventory(GUILD, USER, include_empty=False)
        same = [e for e in entries if e["item_name"] == "Golden Key"]
        self.assertEqual(len(same), 2, "one permanent + one timed record")
        self.assertEqual({e["timed"] for e in same}, {False, True})
        permanent = next(e for e in same if not e["timed"])
        timed = next(e for e in same if e["timed"])
        self.assertEqual(permanent["quantity"], 2)
        self.assertEqual(timed["quantity"], 1)
        self.assertIsNotNone(timed["expires_at"])
        self.assertNotEqual(permanent["entry_key"], timed["entry_key"])

        # The name alone no longer identifies one of them.
        self.assertIsNone(find_entry(entries, item_name="Golden Key"))
        self.assertEqual(
            find_entry(entries, entry_key=timed["entry_key"])["entry_key"],
            timed["entry_key"])
        self.assertEqual(
            find_entry(entries, entry_key=permanent["entry_key"])["quantity"], 2)

    async def test_two_timed_grants_keeps_independent_expiries(self):
        first = await TO.grant_timed_product(
            None, GUILD, USER, item_name="Rope", duration_hours=1,
            item_type="shop_custom")
        second = await TO.grant_timed_product(
            None, GUILD, USER, item_name="Rope", duration_hours=5,
            item_type="shop_custom")
        holdings = await TO.get_timed_holdings(GUILD, USER)
        self.assertEqual(len(holdings), 2, "a grant must never merge into a row")
        self.assertNotEqual(first["expires_at"], second["expires_at"])
        self.assertEqual(
            rows("SELECT COUNT(*) FROM inventory_items"), [(0,)],
            "a timed grant must not create a permanent row")

        # Expiring the short one leaves the long one intact.
        execute("UPDATE timed_holdings SET expires_at=? WHERE id=?",
                (iso_in(-1), int(first["entry_key"].split(":")[1])))
        live = await get_inventory(GUILD, USER, include_empty=False)
        self.assertEqual([e["entry_key"] for e in live], [second["entry_key"]])

    async def test_expired_holding_is_invisible_before_cleanup(self):
        granted = await TO.grant_timed_product(
            None, GUILD, USER, item_name="Lantern", duration_hours=1,
            item_type="shop_custom")
        execute("UPDATE timed_holdings SET expires_at=? WHERE id=?",
                (iso_in(-0.5), int(granted["entry_key"].split(":")[1])))
        self.assertEqual(await get_inventory(GUILD, USER, include_empty=False), [],
                         "reads must filter on the deadline, not on cleanup")
        # ... and the row is still there for the cleanup loop to retire.
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(1,)])

    async def test_unparseable_expiry_counts_as_expired(self):
        granted = await TO.grant_timed_product(
            None, GUILD, USER, item_name="Odd", duration_hours=1,
            item_type="shop_custom")
        execute("UPDATE timed_holdings SET expires_at='not-a-date' WHERE id=?",
                (int(granted["entry_key"].split(":")[1]),))
        self.assertTrue(TO.is_expired("not-a-date"))
        self.assertEqual(await get_inventory(GUILD, USER, include_empty=False), [])

    async def test_remaining_time_is_formatted_from_the_record(self):
        granted = await TO.grant_timed_product(
            None, GUILD, USER, item_name="Torch", duration_hours=3,
            item_type="shop_custom")
        remaining = TO.format_remaining(granted["expires_at"])
        self.assertIsNotNone(remaining)
        self.assertIn("h", remaining)
        self.assertIsNone(TO.format_remaining(iso_in(-1)))


# ── 2. Colors ───────────────────────────────────────────────────────────────

class ColorCategoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        seed_member()
        purge_timed()

    async def test_timed_color_listing_stamps_the_category(self):
        listing = shop_item("color", price=500, name="Flame", role_id=777,
                            duration_hours=24)
        _, person, bot, _ = purchase_ctx(granted_role=role_stub(777))
        execute("UPDATE economy SET balance=5000 WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        itx, person, bot, _ = purchase_ctx(granted_role=role_stub(777))
        await process_purchase(itx, listing)

        holdings = await TO.get_timed_holdings(GUILD, USER)
        self.assertEqual(len(holdings), 1)
        holding = holdings[0]
        self.assertEqual(holding["item_type"], "temp_role")
        self.assertEqual(holding["category"], TO.CATEGORY_COLOR)
        self.assertEqual(holding["product_id"], listing)
        self.assertEqual(holding["role_id"], 777)
        self.assertIsNotNone(holding["expires_at"])

        entries = await get_inventory(GUILD, USER, include_empty=False)
        self.assertEqual(entries[0]["category"], TO.CATEGORY_COLOR)

    async def test_permanent_color_keeps_the_role_identity(self):
        listing = shop_item("color", price=500, name="Sea", role_id=888)
        execute("UPDATE economy SET balance=5000 WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        itx, person, bot, _ = purchase_ctx(granted_role=role_stub(888, "Sea"))
        await process_purchase(itx, listing)
        entries = await get_inventory(GUILD, USER, include_empty=False)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["item_type"], "role")
        self.assertEqual(entries[0]["category"], TO.CATEGORY_COLOR)
        self.assertIsNone(entries[0]["expires_at"], "a permanent Color has no end")

    async def test_role_without_a_color_listing_never_becomes_a_color(self):
        meta = await TO.color_metadata(GUILD, 4242, {"role_id": 4242})
        self.assertNotIn("category", meta)

    async def test_ambiguous_listings_do_not_guess_the_variant(self):
        shop_item("color", price=100, name="Blue A", role_id=900, duration_hours=5)
        shop_item("color", price=200, name="Blue B", role_id=900, duration_hours=9)
        resolved = await TO.resolve_color_category(GUILD, 900)
        self.assertIsNone(resolved["product_id"],
                          "two listings for one role must not pick a variant/expiry")
        self.assertIsNone(resolved["item_name"])
        meta = await TO.color_metadata(GUILD, 900, {"role_id": 900})
        self.assertEqual(meta["category"], TO.CATEGORY_COLOR)
        self.assertNotIn("product_id", meta)

    async def test_single_listing_answers_with_its_product_id(self):
        listing = shop_item("color", price=100, name="Gold", role_id=901,
                            duration_hours=5)
        resolved = await TO.resolve_color_category(GUILD, 901)
        self.assertEqual(resolved["product_id"], listing)

    async def test_disabled_listing_does_not_answer(self):
        execute("UPDATE shop_items SET enabled=0")
        self.assertIsNone(await TO.resolve_color_category(GUILD, 4242))

    async def test_reward_path_stamps_the_category_but_not_an_expiry(self):
        shop_item("color", price=100, name="Rose", role_id=902, duration_hours=5)
        _, person, bot, _ = purchase_ctx(granted_role=role_stub(902, "Rose"))
        result = await give_reward(
            bot, GUILD, USER, "role", role_id=902, item_name="Rose",
            reason="event", source="event")
        self.assertTrue(result["success"], str(result))
        entry = (await get_inventory(GUILD, USER, include_empty=False))[0]
        self.assertEqual(entry["category"], TO.CATEGORY_COLOR)
        self.assertIsNone(entry["expires_at"],
                          "the reward path applies its own duration, never the "
                          "listing's")
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(0,)])


# ── 3. expiry cleanup ───────────────────────────────────────────────────────

class ExpiryCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        seed_member()
        purge_timed()

    async def _expire(self, entry_key):
        execute("UPDATE timed_holdings SET expires_at=? WHERE id=?",
                (iso_in(-1), int(entry_key.split(":")[1])))

    async def test_role_is_removed_once_and_the_record_dies_last(self):
        _, person, bot, guild = purchase_ctx(granted_role=role_stub(950))
        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=1,
            item_type="temp_role", category=TO.CATEGORY_COLOR, role_id=950)
        self.assertTrue(granted["success"], granted)
        person.roles = [role_stub(950)]
        await self._expire(granted["entry_key"])

        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 1, str(stats))
        person.remove_roles.assert_awaited_once()
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(0,)])

    async def test_another_unexpired_holding_keeps_the_role(self):
        _, person, bot, guild = purchase_ctx(granted_role=role_stub(951))
        first = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=1,
            item_type="temp_role", role_id=951)
        second = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=48,
            item_type="temp_role", role_id=951)
        person.roles = [role_stub(951)]
        await self._expire(first["entry_key"])

        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 1, str(stats))
        person.remove_roles.assert_not_awaited()
        left = await TO.get_timed_holdings(GUILD, USER)
        self.assertEqual([h["entry_key"] for h in left], [second["entry_key"]])

    async def test_permanent_role_item_keeps_the_role(self):
        from utils.inventory import give_item
        _, person, bot, _ = purchase_ctx(granted_role=role_stub(952))
        await give_item(GUILD, USER, "Flame", 1, item_type="role",
                        metadata={"role_id": 952})
        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=1,
            item_type="temp_role", role_id=952)
        person.roles = [role_stub(952)]
        await self._expire(granted["entry_key"])
        await TO.cleanup_expired_holdings(bot)
        person.remove_roles.assert_not_awaited()

    async def test_guild_managed_role_is_never_stripped(self):
        # seed_member() defaults to Prestige tier=3; tier 3's role is protected
        # for this member, while a different tier's role (tier 1) is not.
        execute("INSERT OR REPLACE INTO prestige_roles "
                "(guild_id, tier, role_id) VALUES (?,?,?)", (GUILD, 3, 953))
        _, person, bot, _ = purchase_ctx(granted_role=role_stub(953))
        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Tier", duration_hours=1,
            item_type="temp_role", role_id=953)
        person.roles = [role_stub(953)]
        await self._expire(granted["entry_key"])
        await TO.cleanup_expired_holdings(bot)
        person.remove_roles.assert_not_awaited()
        self.assertIsNone(
            await get_equipped(GUILD, USER),
            "expiring the timed holding must not leave a dangling equipped_roles.entry_key")

    async def test_discord_failure_keeps_the_record_as_the_retry_marker(self):
        _, person, bot, _ = purchase_ctx(granted_role=role_stub(954))
        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=1,
            item_type="temp_role", role_id=954)
        person.roles = [role_stub(954)]
        person.remove_roles = AsyncMock(side_effect=RuntimeError("rate limited"))
        await self._expire(granted["entry_key"])

        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 0, str(stats))
        self.assertEqual(stats["kept"], 1, str(stats))
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(1,)],
                         "the row is the only marker that the removal is pending")

        # A later pass, with Discord healthy again, finishes the job.
        person.remove_roles = AsyncMock()
        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 1, str(stats))
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(0,)])

    async def test_equipped_slot_is_cleared_with_the_holding(self):
        _, person, bot, _ = purchase_ctx(granted_role=role_stub(955))
        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=1,
            item_type="temp_role", role_id=955)
        self.assertEqual((await get_equipped(GUILD, USER))["entry_key"],
                         granted["entry_key"])
        person.roles = [role_stub(955)]
        await self._expire(granted["entry_key"])
        await TO.cleanup_expired_holdings(bot)
        self.assertIsNone(await get_equipped(GUILD, USER))

    async def test_cleanup_is_safe_to_run_twice(self):
        _, person, bot, _ = purchase_ctx(granted_role=role_stub(956))
        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=1,
            item_type="temp_role", role_id=956)
        person.roles = [role_stub(956)]
        await self._expire(granted["entry_key"])
        await TO.cleanup_expired_holdings(bot)
        second = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(second, {"removed": 0, "kept": 0, "errors": []})

    def _stale_cache(self, role, *, rest_roles):
        """A cached member that shows no roles, and a REST member that does."""
        _, person, bot, guild = purchase_ctx(granted_role=role)
        rest = SimpleNamespace(**{**person.__dict__})
        rest.roles = list(rest_roles)
        rest.remove_roles = AsyncMock()
        person.roles = []
        person.remove_roles = AsyncMock()
        guild.fetch_member = AsyncMock(return_value=rest)
        return person, rest, bot, guild

    async def test_stale_cache_does_not_orphan_a_worn_role_at_expiry(self):
        role = role_stub(957)
        person, rest, bot, guild = self._stale_cache(role, rest_roles=[])
        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=1,
            item_type="temp_role", role_id=957)
        self.assertTrue(granted["success"], granted)
        rest.roles = [role]          # Discord says worn; the cache says not
        await self._expire(granted["entry_key"])

        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 1, str(stats))
        rest.remove_roles.assert_awaited_once()
        person.remove_roles.assert_not_awaited()
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(0,)])

    async def test_cache_absent_and_rest_absent_removes_nothing_and_retires(self):
        role = role_stub(958)
        person, rest, bot, guild = self._stale_cache(role, rest_roles=[])
        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=1,
            item_type="temp_role", role_id=958)
        await self._expire(granted["entry_key"])

        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 1, str(stats))
        rest.remove_roles.assert_not_awaited()
        person.remove_roles.assert_not_awaited()
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(0,)])

    async def test_failed_rest_check_keeps_the_holding_for_retry(self):
        role = role_stub(959)
        person, rest, bot, guild = self._stale_cache(role, rest_roles=[])
        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=1,
            item_type="temp_role", role_id=959)
        guild.fetch_member = AsyncMock(side_effect=RuntimeError("discord down"))
        await self._expire(granted["entry_key"])

        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 0, str(stats))
        self.assertEqual(stats["kept"], 1, str(stats))
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(1,)])

    async def test_uncached_guild_role_fetched_via_rest_is_still_removed_at_expiry(self):
        """Real discord.py Guild.fetch_role returns an uncached Role, so
        Member.roles omits it even when Member._roles contains the snowflake."""
        import discord
        from discord.state import ConnectionState

        removed_calls = []

        class _DummyHTTP:
            async def get_member(self, guild_id, user_id):
                return {
                    "user": {"id": str(user_id), "username": "u", "discriminator": "0", "avatar": None},
                    "roles": ["9601"],
                    "flags": 0,
                }

            async def get_role(self, guild_id, role_id):
                return {
                    "id": str(role_id),
                    "name": "UncachedVIP",
                    "permissions": "0",
                    "color": 0,
                    "hoist": False,
                    "managed": False,
                    "mentionable": False,
                    "position": 1,
                }

            async def remove_role(self, guild_id, user_id, role_id, reason=None):
                removed_calls.append((int(guild_id), int(user_id), int(role_id), reason))

        state = ConnectionState(
            dispatch=lambda *a, **k: None,
            handlers={},
            hooks={},
            http=_DummyHTTP(),
            intents=discord.Intents.default(),
        )
        real_guild = discord.Guild(
            data={
                "id": str(GUILD),
                "name": "RealGuild",
                "roles": [{
                    "id": str(GUILD),
                    "name": "@everyone",
                    "permissions": "0",
                    "color": 0,
                    "hoist": False,
                    "managed": False,
                    "mentionable": False,
                    "position": 0,
                }],
            },
            state=state,
        )
        cached_member = discord.Member(
            data={
                "user": {"id": str(USER), "username": "u", "discriminator": "0", "avatar": None},
                "roles": [],
                "flags": 0,
            },
            guild=real_guild,
            state=state,
        )
        real_guild._add_member(cached_member)
        bot = SimpleNamespace(get_guild=lambda gid: real_guild if int(gid) == GUILD else None)

        self.assertIsNone(real_guild.get_role(9601))
        self.assertEqual([r.id for r in cached_member.roles], [GUILD])

        hid = await TO.grant_timed_holding(
            GUILD, USER, "UncachedVIP", expires_at=iso_in(-1),
            item_type="temp_role", role_id=9601, source="shop")
        await EE.record_equipped(
            GUILD, USER, "UncachedVIP", role_id=9601,
            entry_key=f"h:{hid}", role_added=True)

        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 1, str(stats))
        self.assertEqual(len(removed_calls), 1)
        self.assertEqual(removed_calls[0][:3], (GUILD, USER, 9601))
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(0,)])
        self.assertIsNone(await get_equipped(GUILD, USER))

    async def test_unresolvable_role_or_unverified_member_keeps_holding_for_retry(self):
        role = role_stub(9602)
        _, person, bot, guild = purchase_ctx(granted_role=role, roles_held=(role,))
        hid = await TO.grant_timed_holding(
            GUILD, USER, "Flame", expires_at=iso_in(-1),
            item_type="temp_role", role_id=9602, source="shop")

        # 1) Member wears the role, but guild.get_role misses and no HTTP role
        # fetch is available -> keep the holding rather than orphaning the role.
        guild.get_role = lambda rid: None
        stats_missing_role = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats_missing_role["removed"], 0, str(stats_missing_role))
        self.assertEqual(stats_missing_role["kept"], 1, str(stats_missing_role))
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?", (hid,)), [(1,)])

        # 2) Cached member shows role absent and fetch_member returns None ->
        # unverified absence must keep the holding rather than retiring it.
        guild.get_role = lambda rid: role if int(rid) == 9602 else None
        person.roles = []
        guild.fetch_member = AsyncMock(return_value=None)
        stats_none_member = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats_none_member["removed"], 0, str(stats_none_member))
        self.assertEqual(stats_none_member["kept"], 1, str(stats_none_member))
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?", (hid,)), [(1,)])

    async def test_unknown_guild_404_keeps_holding_while_stale_cached_departure_retires(self):
        import discord

        role = role_stub(9603)
        _, person, bot, guild = purchase_ctx(granted_role=role, roles_held=(role,))
        hid = await TO.grant_timed_holding(
            GUILD, USER, "Flame", expires_at=iso_in(-1),
            item_type="temp_role", role_id=9603, source="shop")
        await EE.record_equipped(
            GUILD, USER, "Flame", role_id=9603,
            entry_key=f"h:{hid}", role_added=True)

        resp_404 = SimpleNamespace(status=404, reason="Not Found")
        unknown_guild = discord.NotFound(
            resp_404, {"code": 10004, "message": "Unknown Guild"})
        unknown_member = discord.NotFound(
            resp_404, {"code": 10007, "message": "Unknown Member"})

        # 1) Unknown Guild (10004) on fetch_member is NOT member departure.
        person.roles = []
        guild.fetch_member = AsyncMock(side_effect=unknown_guild)
        stats_10004 = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats_10004["removed"], 0, str(stats_10004))
        self.assertEqual(stats_10004["kept"], 1, str(stats_10004))
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?", (hid,)), [(1,)])

        # 2) Stale cached member still shows the role, while remove_roles hits
        # Unknown Member (10007) because the user already left -> retire cleanly.
        person.roles = [role]
        person.remove_roles = AsyncMock(side_effect=unknown_member)
        stats_10007 = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats_10007["removed"], 1, str(stats_10007))
        self.assertEqual(stats_10007["kept"], 0, str(stats_10007))
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?", (hid,)), [(0,)])
        self.assertIsNone(await get_equipped(GUILD, USER))


# ── 4. entry-key targeted equipping ─────────────────────────────────────────

class EquipIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        seed_member()
        purge_timed()

    async def test_equipping_a_timed_entry_records_that_entry(self):
        from utils.inventory import give_item
        await give_item(GUILD, USER, "Flame", 1, item_type="role",
                        metadata={"role_id": 700})
        _, person, bot, _ = purchase_ctx(granted_role=role_stub(701))
        timed = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=4,
            item_type="temp_role", role_id=701)
        person.roles = [role_stub(701)]

        result = await equip_role(bot, GUILD, USER, "Flame",
                                  entry_key=timed["entry_key"])
        self.assertTrue(result["success"], str(result))
        current = await get_equipped(GUILD, USER)
        self.assertEqual(current["entry_key"], timed["entry_key"])
        self.assertEqual(current["role_id"], 701)

    async def test_ambiguous_name_refuses_instead_of_guessing(self):
        from utils.inventory import give_item
        await give_item(GUILD, USER, "Flame", 1, item_type="role",
                        metadata={"role_id": 700})
        _, person, bot, _ = purchase_ctx(granted_role=role_stub(701))
        await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Flame", duration_hours=4,
            item_type="temp_role", role_id=701)
        before = await get_equipped(GUILD, USER)
        result = await equip_role(bot, GUILD, USER, "Flame")
        self.assertFalse(result["success"])
        self.assertIn("more than one", result["error"])
        self.assertEqual(await get_equipped(GUILD, USER), before,
                         "a refused equip must not move the equipped slot")


# ── 5. purchase saga ────────────────────────────────────────────────────────

class PurchaseSagaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=9000)
        purge_timed()
        execute("DELETE FROM purchase_history")
        execute("DELETE FROM shop_purchase_operations")
        execute("DELETE FROM transaction_ledger")

    def _ops(self):
        return rows("SELECT op_id, status, charged, refunded, stock_reserved,"
                    " stock_returned, amount FROM shop_purchase_operations")

    def _history(self):
        return rows("SELECT item_name, price_paid FROM purchase_history")

    async def test_successful_timed_purchase_records_one_finalized_receipt(self):
        listing = shop_item("custom", price=1000, name="Cape",
                            duration_hours=6)
        before = rows("SELECT balance FROM economy")[0][0]
        itx, person, bot, _ = purchase_ctx()
        await process_purchase(itx, listing)

        self.assertEqual(self._history(), [("Cape", 1000)])
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before - 1000)
        statuses = [row[1] for row in self._ops()]
        self.assertEqual(statuses, [TO.PURCHASE_DELIVERED])
        holding = (await TO.get_timed_holdings(GUILD, USER))[0]
        self.assertEqual(
            rows("SELECT expires_at FROM purchase_history")[0][0],
            holding["expires_at"],
            "receipt expiry must be the one delivery actually created")
        self.assertIn("Temporary ownership", reply_text(itx))

    async def test_insufficient_balance_refunds_the_stock_claim(self):
        listing = shop_item("title", price=999999, name="Crown", stock=1)
        itx, person, bot, _ = purchase_ctx()
        await process_purchase(itx, listing)
        self.assertEqual(self._history(), [])
        self.assertEqual(rows("SELECT current_stock FROM shop_items"),
                         [(1,)], "the reserved unit must be given back")
        self.assertEqual(self._ops()[0][1], TO.PURCHASE_FAILED)
        self.assertIn("You need", reply_text(itx))

    async def test_out_of_stock_fails_without_charging_or_answering_success(self):
        listing = shop_item("title", price=100, name="Sold", stock=1, current=0)
        itx, person, bot, _ = purchase_ctx()
        await process_purchase(itx, listing)
        self.assertEqual(self._ops()[0][1], TO.PURCHASE_FAILED)
        self.assertIn("out of stock", reply_text(itx))
        self.assertNotIn("Purchase successful", reply_text(itx))
        self.assertEqual(self._history(), [])

    async def test_delivery_failure_refunds_money_and_stock_once(self):
        # A colour whose Discord role no longer exists: the charge went through,
        # the delivery cannot.
        listing = shop_item("color", price=750, name="Ghost", role_id=4321,
                            duration_hours=5, stock=1)
        itx, person, bot, _ = purchase_ctx(granted_role=None)
        before = rows("SELECT balance FROM economy")[0][0]
        await process_purchase(itx, listing)

        self.assertEqual(self._history(), [], "no receipt for a failed delivery")
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before,
                         "the payment must be returned")
        self.assertEqual(rows("SELECT current_stock FROM shop_items"), [(1,)],
                         "the stock claim must be returned")
        self.assertEqual(self._ops()[0][1], TO.PURCHASE_FAILED)
        self.assertIn("Purchase not completed", reply_text(itx))
        self.assertNotIn("Purchase successful", reply_text(itx))
        refunds = rows("SELECT amount FROM transaction_ledger "
                       "WHERE source='shop_refund'")
        self.assertEqual(len(refunds), 1, "exactly one refund ledger row")

    async def test_uncertain_delivery_is_parked_and_not_refunded(self):
        # A role-backed product: the Discord role was applied, the ownership
        # row was not saved. Refunding here would hand out a free Color.
        listing = shop_item("color", price=500, name="Fog", role_id=611,
                            duration_hours=2)
        itx, person, bot, _ = purchase_ctx(granted_role=role_stub(611, "Fog"))
        before = rows("SELECT balance FROM economy")[0][0]
        with patch.object(TO, "grant_timed_holding",
                          AsyncMock(side_effect=RuntimeError("db gone"))):
            await process_purchase(itx, listing)

        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before - 500,
                         "an uncertain delivery must NOT be refunded")
        self.assertEqual(self._ops()[0][1], TO.PURCHASE_UNCERTAIN)
        self.assertIn("needs a check", reply_text(itx))
        self.assertEqual(self._history(), [])

    async def test_role_added_but_row_lost_is_uncertain(self):
        _, person, bot, _ = purchase_ctx(granted_role=role_stub(610))
        with patch.object(TO, "grant_timed_holding",
                          AsyncMock(side_effect=RuntimeError("db gone"))):
            granted = await TO.grant_timed_product(
                bot, GUILD, USER, item_name="Flame", duration_hours=1,
                item_type="temp_role", role_id=610)
        self.assertFalse(granted["success"])
        self.assertTrue(granted["uncertain"],
                        "the role landed on the member, so a refund would be free")
        person.add_roles.assert_awaited()

    async def test_compensation_is_exactly_once_under_retry(self):
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name="Thing", currency="balance",
            amount=400)
        await TO.update_purchase(op_id, charged=1, stock_reserved=1)
        first = await TO.claim_purchase_transition(
            op_id, from_statuses=(TO.PURCHASE_PENDING,),
            to_status=TO.PURCHASE_FAILED, detail="boom")
        second = await TO.claim_purchase_transition(
            op_id, from_statuses=(TO.PURCHASE_PENDING,),
            to_status=TO.PURCHASE_FAILED, detail="boom")
        self.assertTrue(first)
        self.assertFalse(second, "only one caller may win the transition")

        before = rows("SELECT balance FROM economy")[0][0]
        await TO.refund_purchase(op_id)
        once = rows("SELECT balance FROM economy")[0][0]
        await TO.refund_purchase(op_id)
        twice = rows("SELECT balance FROM economy")[0][0]
        self.assertEqual(once, before + 400)
        self.assertEqual(twice, once, "a second refund pass must credit nothing")

    async def test_reconciliation_finishes_an_interrupted_compensation(self):
        listing = shop_item("title", price=300, name="Half", stock=1)
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="Half",
            currency="balance", amount=300)
        # Simulates: charged, stock taken, then the process died mid-refund.
        await TO.update_purchase(op_id, charged=1, stock_reserved=1,
                                 refunded=1, status=TO.PURCHASE_FAILED)
        execute("UPDATE shop_items SET current_stock=0 WHERE id=?", (listing,))
        stats = await TO.reconcile_purchases()
        self.assertGreaterEqual(stats["completed"], 1, str(stats))
        self.assertEqual(rows("SELECT current_stock FROM shop_items"), [(1,)])

    async def test_stale_pending_purchase_is_parked_not_refunded(self):
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name="Old", currency="balance",
            amount=50)
        execute("UPDATE shop_purchase_operations SET created_at=datetime('now','-2 hours') "
                "WHERE op_id=?", (op_id,))
        before = rows("SELECT balance FROM economy")[0][0]
        stats = await TO.reconcile_purchases(older_than_minutes=15)
        self.assertEqual(stats["uncertain"], 1)
        op = await TO.get_purchase(op_id)
        self.assertEqual(op["status"], TO.PURCHASE_UNCERTAIN)
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before)


# ── 6. shop type model ──────────────────────────────────────────────────────

class ShopTypeModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        seed_member()
        purge_timed()

    def test_public_types_are_the_five_ui_types(self):
        from utils.shop_validation import PUBLIC_SHOP_TYPES
        self.assertEqual(tuple(PUBLIC_SHOP_TYPES),
                         ("custom", "color", "potion", "title", "prestige"))

    def test_color_requires_a_role_and_normalizes_zero_duration(self):
        with self.assertRaises(ShopValidationError):
            shop_input({"name": "C", "type": "color", "price": 10,
                        "duration_hours": 5})
        data = shop_input({"name": "C", "type": "color", "price": 10,
                           "role_id": 5, "duration_hours": 0})
        self.assertIsNone(data.get("duration_hours"),
                          "a zero Duration is permanent, not an instant expiry")

    def test_prestige_and_title_cannot_carry_a_duration(self):
        with self.assertRaises(ShopValidationError):
            shop_input({"name": "P", "type": "prestige", "price": 10,
                        "duration_hours": 5, "prestige_tier": 2})
        with self.assertRaises(ShopValidationError):
            shop_input({"name": "T", "type": "title", "price": 10,
                        "duration_hours": 5})

    def test_legacy_xp_boost_is_still_accepted(self):
        data = shop_input({"name": "B", "type": "xp_boost", "price": 10,
                           "duration_hours": 5, "xp_boost_multiplier": 2})
        self.assertEqual(data["type"], "xp_boost")


# ── 7. audit fixes A–F and uncertain purchase recovery ──────────────────────

class AuditFixTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=9000)
        purge_timed()
        execute("DELETE FROM purchase_history")
        execute("DELETE FROM shop_purchase_operations")
        execute("DELETE FROM transaction_ledger")
        execute("DELETE FROM level_reward_claims")
        execute("DELETE FROM reward_reversals")
        execute("DELETE FROM prestige_roles")
        execute("DELETE FROM boost_config")
        execute("DELETE FROM boost_color_roles")

    async def _expire(self, entry_key: str):
        past = (TO.utcnow() - timedelta(hours=2)).isoformat()
        execute("UPDATE timed_holdings SET expires_at=? WHERE id=?",
                (past, TO.entry_key_id(entry_key)))

    # ── Fix A: Atomic compensation / reservation / charge crash windows ──

    async def test_fix_a_refund_money_crash_before_journal_flag_rolls_back_credit(self):
        listing = shop_item("title", price=500, name="CrashMoney", stock=2)
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="CrashMoney",
            currency="balance", amount=500)
        await TO.update_purchase(
            op_id, charged=1, stock_reserved=1, status=TO.PURCHASE_FAILED)
        execute("UPDATE shop_items SET current_stock=1 WHERE id=?", (listing,))
        before = rows("SELECT balance FROM economy")[0][0]

        real_update = TO.update_purchase
        calls = {"refund_update": 0}

        async def flaky_update(oid, **kwargs):
            if kwargs.get("refunded") == 1 and calls["refund_update"] == 0:
                calls["refund_update"] += 1
                raise RuntimeError("injected crash before refunded=1 commits")
            return await real_update(oid, **kwargs)

        with patch.object(TO, "update_purchase", side_effect=flaky_update):
            first = await TO.refund_purchase(op_id)

        self.assertFalse(first["complete"])
        self.assertEqual(
            rows("SELECT balance FROM economy")[0][0], before,
            "injected failure before refunded=1 must roll back safe_credit")
        op_mid = await TO.get_purchase(op_id)
        self.assertEqual(op_mid["refunded"], 0)
        self.assertEqual(op_mid["stock_returned"], 1)
        self.assertEqual(rows("SELECT current_stock FROM shop_items WHERE id=?",
                              (listing,)), [(2,)])

        # Retry completes the money half once without re-restoring stock.
        second = await TO.refund_purchase(op_id)
        self.assertTrue(second["complete"], str(second))
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before + 500)
        self.assertEqual(rows("SELECT current_stock FROM shop_items WHERE id=?",
                              (listing,)), [(2,)])

    async def test_fix_a_restore_stock_crash_before_journal_flag_rolls_back_stock(self):
        listing = shop_item("title", price=500, name="CrashStock", stock=3)
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="CrashStock",
            currency="balance", amount=500)
        await TO.update_purchase(
            op_id, charged=1, stock_reserved=1, status=TO.PURCHASE_FAILED)
        execute("UPDATE shop_items SET current_stock=2 WHERE id=?", (listing,))
        before = rows("SELECT balance FROM economy")[0][0]

        real_update = TO.update_purchase
        calls = {"stock_update": 0}

        async def flaky_update(oid, **kwargs):
            if kwargs.get("stock_returned") == 1 and calls["stock_update"] == 0:
                calls["stock_update"] += 1
                raise RuntimeError("injected crash before stock_returned=1 commits")
            return await real_update(oid, **kwargs)

        with patch.object(TO, "update_purchase", side_effect=flaky_update):
            first = await TO.refund_purchase(op_id)

        self.assertFalse(first["complete"])
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before + 500,
                         "money refund committed in its own atomic transaction")
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?", (listing,)),
            [(2,)],
            "stock increment must roll back when stock_returned=1 fails")

        second = await TO.refund_purchase(op_id)
        self.assertTrue(second["complete"], str(second))
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before + 500,
                         "retry must not refund money a second time")
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?", (listing,)),
            [(3,)],
            "retry restores stock exactly once")

    async def test_fix_a_stock_reservation_and_charge_are_atomic_with_journal_flags(self):
        import cogs.shop as shop_cog
        listing = shop_item("title", price=400, name="AtomicBuy", stock=2)
        before_bal = rows("SELECT balance FROM economy")[0][0]
        itx, _, _, _ = purchase_ctx()

        real_update = shop_cog.update_purchase

        async def fail_on_stock_flag(oid, **kwargs):
            if kwargs.get("stock_reserved") == 1:
                raise RuntimeError("crash before stock_reserved=1")
            return await real_update(oid, **kwargs)

        with patch.object(shop_cog, "update_purchase", side_effect=fail_on_stock_flag):
            with self.assertRaises(RuntimeError):
                await process_purchase(itx, listing)

        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?", (listing,)),
            [(2,)],
            "stock decrement must roll back if stock_reserved=1 fails")
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before_bal)

        async def fail_on_charge_flag(oid, **kwargs):
            if kwargs.get("charged") == 1:
                raise RuntimeError("crash before charged=1")
            return await real_update(oid, **kwargs)

        with patch.object(shop_cog, "update_purchase", side_effect=fail_on_charge_flag):
            with self.assertRaises(RuntimeError):
                await process_purchase(itx, listing)

        self.assertEqual(
            rows("SELECT balance FROM economy")[0][0], before_bal,
            "balance debit must roll back if charged=1 fails")

    # ── Fix B: Permanent Level role claims & legacy temp_role rows ──

    async def test_fix_b_fulfilled_level_role_claim_prevents_expiry_strip(self):
        role_obj = role_stub(960, "LevelHero")
        _, person, bot, _ = purchase_ctx(granted_role=role_obj)
        execute("""
            INSERT INTO level_reward_claims
                (guild_id, user_id, reward_level, track, reward_ref,
                 payload_json, status, source, created_at)
            VALUES (?, ?, 10, 'role', '10', ?, 'fulfilled', 'xp', ?)
        """, (GUILD, USER, json.dumps({"role_id": 960}), TO.iso()))

        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="HeroGlow", duration_hours=1,
            item_type="temp_role", role_id=960)
        person.roles = [role_obj]
        await self._expire(granted["entry_key"])

        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 1)
        person.remove_roles.assert_not_awaited()
        self.assertIsNone(
            await get_equipped(GUILD, USER),
            "expired holding slot is cleared while Level role stays on member")

    async def test_fix_b_booster_level_claim_requires_active_boost_and_respects_exclusivity(self):
        role_low = role_stub(961, "Lvl5Role")
        role_high = role_stub(962, "Lvl20Role")
        role_boost = role_stub(963, "BoosterLvlRole")
        _, person, bot, _ = purchase_ctx(granted_role=role_boost)

        execute("""
            INSERT INTO level_reward_claims
                (guild_id, user_id, reward_level, track, reward_ref,
                 payload_json, status, source, created_at)
            VALUES (?, ?, 15, 'role', 'booster:15', ?, 'fulfilled', 'xp', ?)
        """, (GUILD, USER, json.dumps({"role_id": 963}), TO.iso()))

        # Non-booster: booster level claim does NOT entitle the role.
        person.premium_since = None
        self.assertIsNone(await TO.role_still_entitled(
            GUILD, USER, 963, bot=bot, member=person))

        # Active booster: booster level claim DOES entitle the role.
        person.premium_since = TO.utcnow()
        self.assertIsNotNone(await TO.role_still_entitled(
            GUILD, USER, 963, bot=bot, member=person))

        # Exclusive progression (`remove_old_reward_role=1`): lower level (5)
        # is superseded by fulfilled higher level (20).
        execute("""
            INSERT INTO leveling_config (guild_id, remove_old_reward_role)
            VALUES (?, 1)
            ON CONFLICT(guild_id) DO UPDATE SET remove_old_reward_role=1
        """, (GUILD,))
        execute("""
            INSERT INTO level_reward_claims
                (guild_id, user_id, reward_level, track, reward_ref,
                 payload_json, status, source, created_at)
            VALUES
                (?, ?, 5, 'role', '5', ?, 'fulfilled', 'xp', ?),
                (?, ?, 20, 'role', '20', ?, 'fulfilled', 'xp', ?)
        """, (GUILD, USER, json.dumps({"role_id": role_low.id}), TO.iso(),
              GUILD, USER, json.dumps({"role_id": role_high.id}), TO.iso()))

        self.assertIsNone(
            await TO.role_still_entitled(
                GUILD, USER, role_low.id, bot=bot, member=person),
            "superseded lower-level role must not block expiry removal")
        self.assertIsNotNone(
            await TO.role_still_entitled(
                GUILD, USER, role_high.id, bot=bot, member=person),
            "highest fulfilled level role must remain entitled")

    async def test_fix_b_stale_legacy_temp_role_inventory_does_not_block_expiry(self):
        from utils.inventory import give_item
        role_obj = role_stub(964, "LegacyTemp")
        _, person, bot, _ = purchase_ctx(granted_role=role_obj)
        past = (TO.utcnow() - timedelta(hours=5)).isoformat()
        await give_item(
            GUILD, USER, "LegacyTemp", 1, item_type="temp_role",
            source="shop", metadata={"role_id": 964, "expires_at": past})
        execute("""
            INSERT INTO temp_roles (guild_id, user_id, role_id, expires_at, source)
            VALUES (?, ?, 964, ?, 'shop')
        """, (GUILD, USER, past))

        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="FreshTemp", duration_hours=1,
            item_type="temp_role", role_id=964)
        person.roles = [role_obj]
        await self._expire(granted["entry_key"])

        self.assertIsNone(
            await TO.role_still_entitled(
                GUILD, USER, 964, exclude_entry_key=granted["entry_key"],
                bot=bot, member=person),
            "expired legacy temp_role inventory row must not keep role alive forever")

    # ── Fix C: Timed Color equip swap on Discord ──

    async def test_fix_c_timed_color_grant_swaps_out_previous_equipped_role(self):
        from utils.inventory import give_item, get_inventory_entries as get_inventory
        old_role = role_stub(970, "OldCrimson")
        new_role = role_stub(971, "NewAzure")
        _, person, bot, guild = purchase_ctx(granted_role=new_role)
        roles_map = {970: old_role, 971: new_role}
        guild.get_role = lambda rid: roles_map.get(int(rid))

        await give_item(GUILD, USER, "OldCrimson", 1, item_type="role",
                        metadata={"role_id": 970, "category": "color"})

        async def _add_roles(r, reason=None):
            if r not in person.roles:
                person.roles.append(r)

        async def _remove_roles(r, reason=None):
            person.roles = [x for x in person.roles if x.id != r.id]

        person.add_roles = AsyncMock(side_effect=_add_roles)
        person.remove_roles = AsyncMock(side_effect=_remove_roles)

        # The Shop equip ADDS the role here (the member was not wearing it).
        # That observation is what records it as "added by this equip", and a
        # later swap may therefore take it off. A role observed as already
        # present before the equip is deliberately preserved instead.
        person.roles = []
        eq_res = await equip_role(bot, GUILD, USER, "OldCrimson")
        self.assertTrue(eq_res["success"], str(eq_res))
        self.assertIn(old_role, person.roles)
        # Count only the Discord calls the timed grant itself makes.
        person.add_roles.reset_mock()
        person.remove_roles.reset_mock()

        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="NewAzure", duration_hours=4,
            item_type="temp_role", category="color", role_id=971)
        self.assertTrue(granted["success"], str(granted))

        person.add_roles.assert_awaited_once()
        person.remove_roles.assert_awaited_once()
        self.assertEqual([r.id for r in person.roles], [971],
                         "old Color role removed from Discord, new Color worn")
        eq_now = await get_equipped(GUILD, USER)
        self.assertEqual(eq_now["entry_key"], granted["entry_key"])
        self.assertEqual(eq_now["role_id"], 971)

        inv = await get_inventory(GUILD, USER)
        names = [it["item_name"] for it in inv]
        self.assertIn("OldCrimson", names,
                      "swapping out the old Color must keep its ownership")
        self.assertIn("NewAzure", names)

    async def test_fix_c_timed_color_grant_keeps_same_role_and_protected_role(self):
        role_same = role_stub(972, "SameEmerald")
        role_next = role_stub(973, "NextGold")
        _, person, bot, guild = purchase_ctx(granted_role=role_same)
        roles_map = {972: role_same, 973: role_next}
        guild.get_role = lambda rid: roles_map.get(int(rid))
        person.roles = [role_same]

        first = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="SameEmerald", duration_hours=2,
            item_type="temp_role", category="color", role_id=972)
        second = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="SameEmerald", duration_hours=6,
            item_type="temp_role", category="color", role_id=972)
        self.assertTrue(first["success"] and second["success"])
        person.remove_roles.assert_not_awaited()
        self.assertEqual((await get_equipped(GUILD, USER))["entry_key"],
                         second["entry_key"])

        # Now make role 972 a fulfilled Level role claim and grant role 973:
        # role 972 must NOT be removed from Discord during the swap!
        execute("""
            INSERT INTO level_reward_claims
                (guild_id, user_id, reward_level, track, reward_ref,
                 payload_json, status, source, created_at)
            VALUES (?, ?, 10, 'role', '10', ?, 'fulfilled', 'xp', ?)
        """, (GUILD, USER, json.dumps({"role_id": 972}), TO.iso()))
        third = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="NextGold", duration_hours=4,
            item_type="temp_role", category="color", role_id=973)
        self.assertTrue(third["success"])
        person.remove_roles.assert_not_awaited()
        self.assertEqual((await get_equipped(GUILD, USER))["entry_key"],
                         third["entry_key"])

    # ── Fix D: Timezone-safe & malformed expiry cleanup selection ──

    async def test_fix_d_expired_holdings_selects_malformed_and_offset_timestamps(self):
        role_a = role_stub(974, "MalformedRole")
        role_b = role_stub(975, "OffsetRole")
        _, person, bot, guild = purchase_ctx(granted_role=role_a)
        roles_map = {974: role_a, 975: role_b}
        guild.get_role = lambda rid: roles_map.get(int(rid))
        person.roles = [role_a, role_b]

        h1 = await TO.grant_timed_holding(
            GUILD, USER, "BadDate", expires_at="not-a-timestamp",
            item_type="temp_role", role_id=974)
        # 1 hour ago in UTC, expressed in +05:00 (lexicographically > UTC now!)
        plus5 = timezone(timedelta(hours=5))
        offset_past = (TO.utcnow() - timedelta(hours=1)).astimezone(plus5).isoformat()
        h2 = await TO.grant_timed_holding(
            GUILD, USER, "OffsetPast", expires_at=offset_past,
            item_type="temp_role", role_id=975)

        exp_keys = {h["entry_key"] for h in await TO.expired_holdings()}
        self.assertIn(f"h:{h1}", exp_keys)
        self.assertIn(f"h:{h2}", exp_keys)

        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 2, str(stats))
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(0,)])

    # ── Fix E: Per-member Prestige/Booster checks & equip repointing ──

    async def test_fix_e_per_member_prestige_and_booster_entitlements(self):
        # Member is at Prestige tier 3 (from seed_member).
        execute("INSERT INTO prestige_roles (guild_id, tier, role_id) VALUES "
                "(?, 1, 981), (?, 3, 983)", (GUILD, GUILD))
        execute("""
            INSERT OR REPLACE INTO boost_config
                (guild_id, enabled, boost1_role_id, boost2_role_id)
            VALUES (?, 1, 984, 985)
        """, (GUILD,))
        execute("""
            INSERT INTO boost_color_roles (guild_id, role_id, role_name, requires_boost_level)
            VALUES (?, 986, 'Pink', 1), (?, 987, 'Gold', 2)
        """, (GUILD, GUILD))

        _, person, bot, _ = purchase_ctx()
        person.premium_since = None
        person.premium_subscription_count = 0

        managed_non_booster = await TO.member_managed_role_ids(
            GUILD, USER, bot=bot, member=person)
        self.assertEqual(
            managed_non_booster, {983},
            "only effective Prestige tier 3 role is protected; tier 1 and booster roles are not")

        # 1x Booster: gains boost1_role_id (984) and level-1 boost color (986),
        # plus effective Prestige becomes VI (6) if VI is not configured or 3 if not.
        person.premium_since = TO.utcnow()
        person.premium_subscription_count = 1
        managed_b1 = await TO.member_managed_role_ids(
            GUILD, USER, bot=bot, member=person)
        self.assertIn(984, managed_b1)
        self.assertIn(986, managed_b1)
        self.assertNotIn(985, managed_b1, "1 boost must not protect 2-boost role")
        self.assertNotIn(987, managed_b1, "1 boost must not protect level-2 boost color")

        # 2x Booster: gains boost2_role_id (985) and level-2 boost color (987).
        person.premium_subscription_count = 2
        person.premium_since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        managed_b2 = await TO.member_managed_role_ids(
            GUILD, USER, bot=bot, member=person)
        self.assertIn(985, managed_b2)
        self.assertIn(987, managed_b2)

    async def test_fix_e_repoint_equipped_entry_key_when_expired_holding_retained_by_permanent(self):
        from utils.inventory import give_item, get_inventory_entries as get_inventory
        role_obj = role_stub(988, "SharedColor")
        _, person, bot, _ = purchase_ctx(granted_role=role_obj)
        await give_item(GUILD, USER, "SharedColor", 1, item_type="role",
                        metadata={"role_id": 988, "category": "color"})
        perm_entry = [it for it in await get_inventory(GUILD, USER)
                      if not it["timed"]][0]

        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="SharedColor", duration_hours=1,
            item_type="temp_role", category="color", role_id=988)
        self.assertEqual((await get_equipped(GUILD, USER))["entry_key"],
                         granted["entry_key"])

        person.roles = [role_obj]
        await self._expire(granted["entry_key"])
        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 1)
        person.remove_roles.assert_not_awaited()

        eq_after = await get_equipped(GUILD, USER)
        self.assertIsNotNone(eq_after)
        self.assertEqual(
            eq_after["entry_key"], perm_entry["entry_key"],
            "equipped_roles.entry_key must repoint to the surviving permanent entry")

    # ── Fix F: Permanent role partial delivery & pre-existing item safety ──

    async def test_fix_f_permanent_role_failure_restores_prior_inventory_and_marks_uncertain_when_role_added(self):
        from utils.inventory import give_item, get_inventory_entries as get_inventory
        role_obj = role_stub(989, "PermShade")
        listing = shop_item("color", price=600, name="PermShade",
                            role_id=989, duration_hours=None, stock=2)
        itx, person, bot, _ = purchase_ctx(granted_role=role_obj)

        # Case 1: Member already owns a permanent item named "PermShade", and
        # Discord add_roles fails with a definite pre-application rejection
        # (403 Forbidden). Prior inventory row must be preserved intact and
        # purchase cleanly refunded (not uncertain).
        import discord
        await give_item(GUILD, USER, "PermShade", 1, item_type="role",
                        source="event",
                        metadata={"role_id": 989, "category": "color",
                                  "custom_tag": "keep_me"})
        before_bal = rows("SELECT balance FROM economy")[0][0]
        forbidden_403 = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"),
            {"code": 50013, "message": "Missing Permissions"})
        person.add_roles = AsyncMock(side_effect=forbidden_403)
        await process_purchase(itx, listing)

        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before_bal,
                         "clean failure before role_added must refund")
        inv = [it for it in await get_inventory(GUILD, USER)
               if it["item_name"] == "PermShade"]
        self.assertEqual(len(inv), 1)
        self.assertEqual(inv[0]["source"], "event",
                         "pre-existing permanent item must be restored, not deleted")
        self.assertEqual(inv[0]["metadata"].get("custom_tag"), "keep_me")

        # Case 2: Discord role IS added, but swap_and_record_equipped raises
        # after add_roles succeeded -> purchase must be marked UNCERTAIN and
        # NOT refunded!
        execute("DELETE FROM inventory_items WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        execute("DELETE FROM shop_purchase_operations")

        async def _add_ok(r, reason=None):
            if r not in person.roles:
                person.roles.append(r)

        person.add_roles = AsyncMock(side_effect=_add_ok)
        before_bal2 = rows("SELECT balance FROM economy")[0][0]
        import utils.equip_engine as eq_mod
        with patch.object(eq_mod, "swap_and_record_equipped",
                          AsyncMock(side_effect=RuntimeError("db locked after role add"))):
            await process_purchase(itx, listing)

        op = (await TO.list_purchase_operations(status=TO.PURCHASE_UNCERTAIN))[0]
        self.assertEqual(op["status"], TO.PURCHASE_UNCERTAIN)
        self.assertEqual(
            rows("SELECT balance FROM economy")[0][0], before_bal2 - 600,
            "must NOT refund when Discord role was already added")

    # ── Section 4: Uncertain purchase inspection & recovery CLI ──

    async def test_section_4_uncertain_purchase_inspection_and_operator_recovery(self):
        listing = shop_item("color", price=550, name="MysteryHue",
                            role_id=990, duration_hours=3, stock=2)
        itx, person, bot, guild_stub = purchase_ctx(granted_role=role_stub(990, "MysteryHue"))
        before_bal = rows("SELECT balance FROM economy")[0][0]

        with patch.object(TO, "grant_timed_holding",
                          AsyncMock(side_effect=RuntimeError("db interrupted"))):
            await process_purchase(itx, listing)

        ops = await TO.list_purchase_operations(status=TO.PURCHASE_UNCERTAIN)
        self.assertEqual(len(ops), 1)
        op_id = ops[0]["op_id"]

        # 1. Read-only inspection mutates nothing.
        evidence = await TO.inspect_purchase_operation(op_id)
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence["operation"]["status"], TO.PURCHASE_UNCERTAIN)
        self.assertEqual(evidence["shop_item"]["id"], listing)
        self.assertEqual(evidence["member_wallet"]["balance"], before_bal - 550)
        rendered = TO.format_purchase_inspection(evidence)
        self.assertIn(op_id, rendered)
        self.assertIn("MysteryHue", rendered)

        # 2. Refuses without confirmed=True (or --yes on CLI).
        unconfirmed = await TO.resolve_purchase_operation(
            op_id, action="refund", confirmed=False)
        self.assertFalse(unconfirmed["success"])
        self.assertEqual((await TO.get_purchase(op_id))["status"],
                         TO.PURCHASE_UNCERTAIN)
        cli_dry = await TO._cli_async(["--op-id", op_id, "--resolve", "refund"])
        self.assertEqual(cli_dry, 2)
        self.assertEqual((await TO.get_purchase(op_id))["status"],
                         TO.PURCHASE_UNCERTAIN)

        # 3a. The role was applied and is still on the member: an operator's
        # note is not evidence. The refund is refused until Discord shows the
        # role absent.
        role_stub_990 = role_stub(990, "MysteryHue")
        person.roles.append(role_stub_990)  # the applied role, as Discord reports it
        blocked = await TO.resolve_purchase_operation(
            op_id, action="refund", confirmed=True, note="verified role removed manually")
        self.assertFalse(blocked["success"], blocked)
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before_bal - 550)

        # 3b. The operator really removes the role; the reconciler observes the
        # absence with an authoritative fetch (after the settle window).
        person.roles.remove(role_stub_990)
        guild_stub.fetch_member = AsyncMock(return_value=person)
        observed = await TO.reconcile_delivery_intents(bot, settle_seconds=0)
        self.assertEqual(observed["settled"], 1, observed)

        # 3c. Resolve via refund (--yes): refunds balance + restores stock once,
        # transitions to refunded, and preserves audit trail.
        cli_ok = await TO._cli_async([
            "--op-id", op_id, "--resolve", "refund", "--yes",
            "--note", "verified role removed manually"
        ])
        self.assertEqual(cli_ok, 0)
        resolved_op = await TO.get_purchase(op_id)
        self.assertEqual(resolved_op["status"], TO.PURCHASE_REFUNDED)
        self.assertEqual(resolved_op["refunded"], 1)
        self.assertEqual(resolved_op["stock_returned"], 1)
        self.assertIn("verified role removed manually", resolved_op["detail"])
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before_bal)
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?", (listing,)),
            [(2,)])

        # 4. Re-running resolution on an already-refunded operation is refused.
        again = await TO.resolve_purchase_operation(
            op_id, action="refund", confirmed=True)
        self.assertFalse(again["success"])
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before_bal)

        # 5. Resolve a second uncertain operation as `delivered`.
        op2 = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="MysteryHue",
            currency="balance", amount=550)
        await TO.update_purchase(
            op2, charged=1, stock_reserved=1, status=TO.PURCHASE_UNCERTAIN,
            detail="manual check pending")
        res_deliv = await TO.resolve_purchase_operation(
            op2, action="delivered", confirmed=True,
            note="holding granted manually")
        self.assertTrue(res_deliv["success"], str(res_deliv))
        self.assertEqual((await TO.get_purchase(op2))["status"],
                         TO.PURCHASE_DELIVERED)
        self.assertIn("holding granted manually",
                      (await TO.get_purchase(op2))["detail"])

    async def test_fix_b_reversed_level_claim_does_not_block_expiry(self):
        from utils import level_ops as ops
        role_obj = role_stub(991, "ReversedLvlRole")
        _, person, bot, _ = purchase_ctx(granted_role=role_obj)
        claim_id = execute("""
            INSERT INTO level_reward_claims
                (guild_id, user_id, reward_level, track, reward_ref,
                 payload_json, status, source, created_at)
            VALUES (?, ?, 10, 'role', '10', ?, 'fulfilled', 'xp', ?)
        """, (GUILD, USER, json.dumps({"role_id": 991}), TO.iso()))
        execute("""
            INSERT INTO reward_reversals
                (reversal_id, operation_id, guild_id, user_id, claim_id,
                 kind, quantity, status, reason, created_at)
            VALUES ('rev-991', 'op-991', ?, ?, ?, 'role',
                    1, ?, 'rolled back', ?)
        """, (GUILD, USER, claim_id, ops.STATUS_APPLIED, TO.iso()))

        self.assertIsNone(
            await TO.role_still_entitled(
                GUILD, USER, 991, bot=bot, member=person),
            "a reversed Level role claim must not keep the Discord role")

    async def test_section_4_cli_script_subprocess_end_to_end(self):
        import os
        import subprocess
        import sys
        from database import DB_PATH

        listing = shop_item("color", price=300, name="SubprocHue",
                            role_id=992, duration_hours=2, stock=1)
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="SubprocHue",
            currency="balance", amount=300)
        await TO.update_purchase(
            op_id, charged=1, stock_reserved=1, status=TO.PURCHASE_UNCERTAIN,
            detail="subprocess test")
        execute("UPDATE shop_items SET current_stock=0 WHERE id=?", (listing,))
        before_bal = rows("SELECT balance FROM economy")[0][0]

        env = dict(os.environ, DATABASE_PATH=DB_PATH)
        script = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "scripts", "recover_shop_purchases.py")

        # 1. List uncertain operations (JSON)
        listed = subprocess.run(
            [sys.executable, script, "--json"],
            env=env, capture_output=True, text=True, check=True)
        payload = json.loads(listed.stdout)
        self.assertEqual(len(payload["operations"]), 1)
        self.assertEqual(payload["operations"][0]["op_id"], op_id)

        # 2. Dry-run without --yes exits with code 2 and does not mutate
        dry = subprocess.run(
            [sys.executable, script, "--op-id", op_id, "--resolve", "refund"],
            env=env, capture_output=True, text=True)
        self.assertEqual(dry.returncode, 2)
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], before_bal)

        # 3. Resolve with --yes refunds once and exits 0
        resolved = subprocess.run(
            [sys.executable, script, "--op-id", op_id, "--resolve", "refund",
             "--yes", "--note", "cli resolved", "--json"],
            env=env, capture_output=True, text=True, check=True)
        res_json = json.loads(resolved.stdout)
        self.assertTrue(res_json["success"])
        self.assertEqual(res_json["status"], TO.PURCHASE_REFUNDED)
        self.assertEqual(rows("SELECT balance FROM economy")[0][0],
                         before_bal + 300)
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?", (listing,)),
            [(1,)])

    async def test_adversarial_audit_transaction_and_ledger_boundaries(self):
        import aiosqlite
        from database import DB_PATH
        from utils.economy_safe import (
            safe_credit, safe_deduct, safe_decrement_stock,
        )
        import utils.ledger as ledger_mod

        listing = shop_item("color", price=400, name="BoundHue",
                            role_id=993, duration_hours=2, stock=3)
        start_bal = rows("SELECT balance FROM economy")[0][0]
        start_ledger = len(rows("SELECT id FROM transaction_ledger"))

        # 1. Caller-owned BEGIN IMMEDIATE rollback undoes safe_credit,
        # safe_deduct, safe_decrement_stock, restore_stock, log_transaction,
        # and update_purchase together.
        op_tx = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="BoundHue",
            currency="balance", amount=400)
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            await safe_decrement_stock(listing, db=db)
            await safe_deduct(GUILD, USER, 400, currency="balance",
                              reason="tx test", source="shop", db=db)
            await safe_credit(GUILD, USER, 100, currency="balance",
                              reason="tx credit", source="shop", db=db)
            await TO.restore_stock(listing, db=db)
            await TO.update_purchase(
                op_tx, stock_reserved=1, charged=1, db=db)
            await db.execute("ROLLBACK")

        self.assertEqual(rows("SELECT balance FROM economy")[0][0], start_bal)
        self.assertEqual(len(rows("SELECT id FROM transaction_ledger")),
                         start_ledger)
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?", (listing,)),
            [(3,)])
        op_after = await TO.get_purchase(op_tx)
        self.assertEqual(op_after["stock_reserved"], 0)
        self.assertEqual(op_after["charged"], 0)

        # 2. If log_transaction raises inside caller-owned `db=`, safe_deduct
        # propagates the failure so process_purchase rolls back the debit AND
        # releases reserved stock via refund_purchase.
        itx, _, _, _ = purchase_ctx(granted_role=role_stub(993, "BoundHue"))
        with patch.object(ledger_mod, "log_transaction",
                          AsyncMock(side_effect=RuntimeError("ledger disk full"))):
            with self.assertRaises(RuntimeError):
                await process_purchase(itx, listing)

        self.assertEqual(rows("SELECT balance FROM economy")[0][0], start_bal,
                         "ledger failure in caller-owned tx must roll back debit")
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?", (listing,)),
            [(3,)],
            "reserved stock must be released when charge tx fails after stock_reserved=1")
        latest_op = rows(
            "SELECT status, stock_reserved, charged, stock_returned "
            "FROM shop_purchase_operations WHERE op_id != ? "
            "ORDER BY rowid DESC LIMIT 1", (op_tx,))[0]
        self.assertEqual(latest_op, (TO.PURCHASE_FAILED, 0, 0, 0))

        # 3. Interruption after stock_returned=1 before operator finalizes
        # status=refunded: resolve_purchase_operation(action='refund') finalizes
        # status=refunded without double-crediting or double-restoring stock.
        op_half = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="BoundHue",
            currency="balance", amount=400)
        await TO.update_purchase(
            op_half, stock_reserved=1, charged=1,
            refunded=1, stock_returned=1, status=TO.PURCHASE_FAILED)
        retry_res = await TO.resolve_purchase_operation(
            op_half, action="refund", confirmed=True,
            note="finalize interrupted refund")
        self.assertTrue(retry_res["success"])
        self.assertEqual((await TO.get_purchase(op_half))["status"],
                         TO.PURCHASE_REFUNDED)
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], start_bal)
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?", (listing,)),
            [(3,)])

    async def test_adversarial_audit_swap_order_legacy_null_key_and_db_failure(self):
        from utils.inventory import give_item
        from utils.equip_engine import unequip_role
        import utils.equip_engine as eq_mod

        r_old = role_stub(994, "LegacyFlame")
        r_new = role_stub(995, "AzureWave")
        _, person, bot, guild = purchase_ctx(granted_role=r_old)
        roles_map = {994: r_old, 995: r_new}
        guild.get_role = lambda rid: roles_map.get(int(rid))
        person.roles.append(r_old)

        # Seed two permanent role items and a legacy equipped_roles row with entry_key=NULL
        await give_item(GUILD, USER, "LegacyFlame", 1, item_type="role",
                        source="shop", metadata={"role_id": 994, "category": "color"})
        await give_item(GUILD, USER, "AzureWave", 1, item_type="role",
                        source="shop", metadata={"role_id": 995, "category": "color"})
        execute("""
            INSERT OR REPLACE INTO equipped_roles
                (guild_id, user_id, item_name, role_id, entry_key)
            VALUES (?, ?, 'LegacyFlame', 994, NULL)
        """, (GUILD, USER))

        inv = await get_inventory(GUILD, USER)
        flame_entry = next(it for it in inv if it["item_name"] == "LegacyFlame")
        azure_entry = next(it for it in inv if it["item_name"] == "AzureWave")

        # 1. Re-equipping the same permanent item upgrades legacy NULL entry_key
        # without removing the Discord role.
        call_order = []

        async def _track_add(r, reason=None):
            call_order.append(("add", r.id))
            if r not in person.roles:
                person.roles.append(r)

        async def _track_rem(r, reason=None):
            call_order.append(("remove", r.id))
            person.roles = [x for x in person.roles if x.id != r.id]

        person.add_roles = AsyncMock(side_effect=_track_add)
        person.remove_roles = AsyncMock(side_effect=_track_rem)

        res_same = await equip_role(
            bot, GUILD, USER, "LegacyFlame",
            entry_key=flame_entry["entry_key"])
        self.assertTrue(res_same["success"])
        self.assertEqual(call_order, [], "re-equipping already worn role must not add/remove")
        self.assertEqual((await get_equipped(GUILD, USER))["entry_key"],
                         flame_entry["entry_key"])
        # The re-equip saw the role already worn, so the upgraded row records
        # that observation (0). A role recorded as already present is preserved
        # by a later Unequip/swap instead of being stripped.
        upgraded = await get_equipped(GUILD, USER)
        self.assertEqual((upgraded["role_added"],
                          upgraded["role_added_role_id"]), (0, 994))
        self.assertIs(eq_mod.observed_role_state(upgraded), False)

        # Reset back to legacy NULL entry_key to test DB failure & swap order
        execute("UPDATE equipped_roles SET entry_key = NULL WHERE guild_id=? AND user_id=?",
                (GUILD, USER))

        # 2. If record_equipped fails with a DB error, the member must never
        # lose the old role: the slot is still the old one, so the role it
        # records is preserved (here it was observed as already present, so it
        # is not even a candidate for removal).
        with patch.object(eq_mod, "record_equipped",
                          AsyncMock(side_effect=RuntimeError("sqlite disk I/O error"))):
            res_dbfail = await equip_role(
                bot, GUILD, USER, "AzureWave",
                entry_key=azure_entry["entry_key"])
        self.assertFalse(res_dbfail["success"])
        self.assertIn(r_old, person.roles,
                      "old role must remain on Discord if DB write fails")
        self.assertEqual((await get_equipped(GUILD, USER))["role_id"], 994)
        self.assertNotIn(("remove", 994), call_order,
                         "the old slot records the role, so it must not be removed")

        # Remove r_new from person.roles to test clean swap call order
        if r_new in person.roles:
            person.roles.remove(r_new)
        call_order.clear()

        # 3. Clean swap from LegacyFlame (994) -> AzureWave (995). Seed the row
        # with the observation an equip that ADDED the role writes: that is the
        # case in which the swap may take the old role off. add_roles(995) MUST
        # be called strictly BEFORE remove_roles(994), and the slot is written
        # only after the old role is resolved.
        execute("DELETE FROM equipped_roles")
        await eq_mod.record_equipped(GUILD, USER, "LegacyFlame", role_id=994,
                                     entry_key=None, role_added=True)
        res_swap = await equip_role(
            bot, GUILD, USER, "AzureWave",
            entry_key=azure_entry["entry_key"])
        self.assertTrue(res_swap["success"])
        self.assertEqual(call_order, [("add", 995), ("remove", 994)],
                         "new role must be added before old role is removed")
        self.assertIn(r_new, person.roles)
        self.assertNotIn(r_old, person.roles)

        # 4. A LEGACY row (NULL entry_key AND no record of who added the role)
        # is never acted on: the role and the slot stay, and the result says the
        # outcome is uncertain. A timed holding entry_key is still refused for
        # a legacy row.
        execute("""
            UPDATE equipped_roles
            SET item_name='AzureWave', role_id=995, entry_key=NULL,
                role_added=NULL, role_added_role_id=NULL
            WHERE guild_id=? AND user_id=?
        """, (GUILD, USER))
        refuse_timed = await unequip_role(
            bot, GUILD, USER, "AzureWave", entry_key="h:999")
        self.assertFalse(refuse_timed["success"])
        legacy_unequip = await unequip_role(
            bot, GUILD, USER, "AzureWave", entry_key=azure_entry["entry_key"])
        self.assertFalse(legacy_unequip["success"])
        self.assertTrue(legacy_unequip["uncertain"])
        self.assertIn(r_new, person.roles,
                      "a legacy row must never remove a role it cannot account for")
        self.assertEqual((await get_equipped(GUILD, USER))["role_id"], 995)
        # Admin remediation: once the role is off Discord by hand, the same
        # call clears the obsolete legacy slot through the documented predicate.
        person.roles = [r for r in person.roles if r.id != r_new.id]
        ok_legacy_unequip = await unequip_role(
            bot, GUILD, USER, "AzureWave", entry_key=azure_entry["entry_key"])
        self.assertTrue(ok_legacy_unequip["success"])
        self.assertIsNone(await get_equipped(GUILD, USER))

    async def test_adversarial_audit_cli_db_safety_and_note_requirement(self):
        import os
        import subprocess
        import sys
        from database import DB_PATH

        script = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "scripts", "recover_shop_purchases.py")

        # 1. Importing scripts/recover_shop_purchases.py has no side effects.
        import importlib.util
        spec = importlib.util.spec_from_file_location("recover_cli_mod", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertTrue(callable(mod.main))

        # 2. Running without --db and without DATABASE_PATH refuses with exit code 2.
        env_no_db = {k: v for k, v in os.environ.items() if k != "DATABASE_PATH"}
        no_db = subprocess.run(
            [sys.executable, script, "--json"],
            env=env_no_db, capture_output=True, text=True)
        self.assertEqual(no_db.returncode, 2)
        self.assertIn("explicit database target", no_db.stdout)

        # 3. Running with --db pointing to a nonexistent file refuses with exit code 2
        # and does not create the file.
        missing_path = DB_PATH + ".does_not_exist.sqlite"
        if os.path.exists(missing_path):
            os.remove(missing_path)
        missing_res = subprocess.run(
            [sys.executable, script, "--db", missing_path, "--json"],
            env=env_no_db, capture_output=True, text=True)
        self.assertEqual(missing_res.returncode, 2)
        self.assertFalse(os.path.exists(missing_path))

        # 4. --resolve --yes without --note refuses with exit code 2 and does not mutate.
        listing = shop_item("color", price=250, name="CliGuardHue",
                            role_id=996, duration_hours=2, stock=1)
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="CliGuardHue",
            currency="balance", amount=250)
        await TO.update_purchase(
            op_id, charged=1, stock_reserved=1, status=TO.PURCHASE_UNCERTAIN,
            detail="awaiting note")
        no_note = subprocess.run(
            [sys.executable, script, "--db", DB_PATH, "--op-id", op_id,
             "--resolve", "delivered", "--yes", "--json"],
            env=env_no_db, capture_output=True, text=True)
        self.assertEqual(no_note.returncode, 2)
        self.assertEqual((await TO.get_purchase(op_id))["status"],
                         TO.PURCHASE_UNCERTAIN)

        # 5. --resolve delivered --yes --note succeeds with explicit --db (no env var).
        ok_deliv = subprocess.run(
            [sys.executable, script, "--db", DB_PATH, "--op-id", op_id,
             "--resolve", "delivered", "--yes",
             "--note", "verified Discord role present", "--json"],
            env=env_no_db, capture_output=True, text=True, check=True)
        self.assertTrue(json.loads(ok_deliv.stdout)["success"])
        self.assertEqual((await TO.get_purchase(op_id))["status"],
                         TO.PURCHASE_DELIVERED)

    async def test_finding_1_refund_vs_delivery_race_and_stale_snapshot_guard(self):
        import asyncio

        listing = shop_item("color", price=500, name="RaceHue",
                            role_id=997, duration_hours=2, stock=2)
        start_bal = rows("SELECT balance FROM economy")[0][0]

        # ── Subcase A: Refund commits refunded=1, then a concurrent/interleaved
        # `delivered` resolution (and direct `claim_purchase_transition` with a
        # stale snapshot) attempts to mark the operation `delivered` BEFORE
        # stock restoration or final status update runs.
        op1 = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="RaceHue",
            currency="balance", amount=500)
        await TO.update_purchase(
            op1, charged=1, stock_reserved=1, status=TO.PURCHASE_UNCERTAIN,
            detail="race subcase A")
        execute("UPDATE shop_items SET current_stock=1 WHERE id=?", (listing,))

        real_restore = TO.restore_stock
        race_results = {}

        async def _restore_with_interleaved_delivered(item_id, *, db=None):
            # At this exact point, refund_purchase's first BEGIN IMMEDIATE has
            # committed `refunded=1`, while `status` is still `uncertain` and
            # `stock_returned` is still `0`. Note that `db` here is the open
            # stock-restore transaction, so we test the race right BEFORE
            # `restore_stock` runs by releasing/testing via a separate hook.
            return await real_restore(item_id, db=db)

        real_refund_purchase = TO.refund_purchase

        async def _interleaved_refund(oid, **kwargs):
            # Run money refund step by temporarily failing stock restore, then
            # run concurrent delivered attempts while refunded=1 & status='uncertain',
            # then finish stock restore.
            calls = {"n": 0}

            async def _fail_once(item_id, *, db=None):
                if calls["n"] == 0:
                    calls["n"] += 1
                    raise RuntimeError("pause between money credit and stock restore")
                return await real_restore(item_id, db=db)

            with patch.object(TO, "restore_stock", side_effect=_fail_once):
                partial = await real_refund_purchase(oid, **kwargs)
            self.assertFalse(partial["complete"])
            mid_op = await TO.get_purchase(oid)
            self.assertEqual(mid_op["status"], TO.PURCHASE_UNCERTAIN)
            self.assertEqual(mid_op["refunded"], 1)
            self.assertEqual(mid_op["stock_returned"], 0)

            # Now attempt BOTH a high-level `resolve_purchase_operation(action='delivered')`
            # AND a low-level `claim_purchase_transition(..., to_status=PURCHASE_DELIVERED)`
            # simulating a caller that read `op` before `refunded=1` was set.
            race_results["resolve_delivered"] = await TO.resolve_purchase_operation(
                oid, action="delivered", confirmed=True,
                note="concurrent delivered after refund started")
            race_results["raw_claim_delivered"] = await TO.claim_purchase_transition(
                oid,
                from_statuses=(TO.PURCHASE_UNCERTAIN, TO.PURCHASE_FAILED),
                to_status=TO.PURCHASE_DELIVERED,
                detail="stale snapshot bypass attempt",
            )
            # Now complete the remaining half of refund_purchase:
            return await real_refund_purchase(oid, **kwargs)

        with patch.object(TO, "refund_purchase", side_effect=_interleaved_refund):
            res_refund = await TO.resolve_purchase_operation(
                op1, action="refund", confirmed=True,
                note="operator refund")

        self.assertFalse(
            race_results["resolve_delivered"]["success"],
            "delivered resolution must be rejected once refunded=1 is committed")
        self.assertFalse(
            race_results["raw_claim_delivered"],
            "SQL WHERE clause in claim_purchase_transition must block delivered when refunded=1")
        self.assertTrue(res_refund["success"], str(res_refund))
        final_op1 = await TO.get_purchase(op1)
        self.assertEqual(final_op1["status"], TO.PURCHASE_REFUNDED)
        self.assertEqual(final_op1["refunded"], 1)
        self.assertEqual(final_op1["stock_returned"], 1)
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], start_bal + 500)
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?", (listing,)),
            [(2,)])

        # ── Subcase B: Also verify that `stock_returned=1` alone (e.g. Free item
        # with charged=0, stock_reserved=1) blocks `delivered` at the SQL level.
        op_free = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="RaceHue",
            currency="balance", amount=0)
        await TO.update_purchase(
            op_free, charged=0, stock_reserved=1, stock_returned=1,
            status=TO.PURCHASE_UNCERTAIN, detail="stock already returned")
        self.assertFalse(await TO.claim_purchase_transition(
            op_free,
            from_statuses=(TO.PURCHASE_UNCERTAIN, TO.PURCHASE_FAILED),
            to_status=TO.PURCHASE_DELIVERED,
            detail="must fail because stock_returned=1",
        ))
        deliv_free = await TO.resolve_purchase_operation(
            op_free, action="delivered", confirmed=True, note="must fail")
        self.assertFalse(deliv_free["success"])
        self.assertEqual((await TO.get_purchase(op_free))["status"],
                         TO.PURCHASE_UNCERTAIN)

        # ── Subcase C: Concurrent `delivered` vs `refund` where `delivered`
        # commits first — `refund` must fail without crediting money or stock.
        bal_before_c = rows("SELECT balance FROM economy")[0][0]
        execute("UPDATE shop_items SET current_stock=1 WHERE id=?", (listing,))
        op2 = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="RaceHue",
            currency="balance", amount=500)
        await TO.update_purchase(
            op2, charged=1, stock_reserved=1, status=TO.PURCHASE_UNCERTAIN,
            detail="race subcase C")

        async def _refund_after_delivered_wins(oid, **kwargs):
            # Delivered wins right before refund_purchase enters its BEGIN IMMEDIATE
            deliv_win = await TO.resolve_purchase_operation(
                oid, action="delivered", confirmed=True,
                note="delivered won first")
            self.assertTrue(deliv_win["success"])
            return await real_refund_purchase(oid, **kwargs)

        with patch.object(TO, "refund_purchase",
                          side_effect=_refund_after_delivered_wins):
            refund_lose = await TO.resolve_purchase_operation(
                op2, action="refund", confirmed=True,
                note="late refund attempt")

        self.assertFalse(refund_lose["success"],
                         "refund must fail when delivered won the race")
        final_op2 = await TO.get_purchase(op2)
        self.assertEqual(final_op2["status"], TO.PURCHASE_DELIVERED)
        self.assertEqual(final_op2["refunded"], 0)
        self.assertEqual(final_op2["stock_returned"], 0)
        self.assertEqual(rows("SELECT balance FROM economy")[0][0], bal_before_c,
                         "no money may be refunded when delivered won")
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?", (listing,)),
            [(1,)],
            "no stock may be restored when delivered won")

        # ── Subcase D: Overlapping concurrent `refund` vs `refund` via asyncio.gather
        # credits money once, restores stock once, and only one caller wins finalization.
        op3 = await TO.open_purchase(
            GUILD, USER, item_id=listing, item_name="RaceHue",
            currency="balance", amount=500)
        await TO.update_purchase(
            op3, charged=1, stock_reserved=1, status=TO.PURCHASE_UNCERTAIN,
            detail="race subcase D")
        r1, r2 = await asyncio.gather(
            TO.resolve_purchase_operation(
                op3, action="refund", confirmed=True, note="concurrent 1"),
            TO.resolve_purchase_operation(
                op3, action="refund", confirmed=True, note="concurrent 2"),
        )
        self.assertEqual(
            sorted([r1["success"], r2["success"]]), [False, True],
            "exactly one concurrent refund resolution may win finalization")
        final_op3 = await TO.get_purchase(op3)
        self.assertEqual(final_op3["status"], TO.PURCHASE_REFUNDED)
        self.assertEqual(final_op3["refunded"], 1)
        self.assertEqual(final_op3["stock_returned"], 1)
        self.assertEqual(
            rows("SELECT balance FROM economy")[0][0], bal_before_c + 500,
            "concurrent refunds must credit balance only once")
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?", (listing,)),
            [(2,)],
            "concurrent refunds must restore stock only once")

    async def test_finding_2_entitlement_checks_fail_safely_and_recover(self):
        from utils.equip_engine import unequip_role

        r_plain = role_stub(998, "PlainTimedColor")
        r_shared = role_stub(999, "SharedLevelColor")
        _, person, bot, guild = purchase_ctx(granted_role=r_plain)
        roles_map = {998: r_plain, 999: r_shared}
        guild.get_role = lambda rid: roles_map.get(int(rid))

        async def _add_role(r, reason=None):
            if r not in person.roles:
                person.roles.append(r)

        async def _rem_role(r, reason=None):
            person.roles = [x for x in person.roles if x.id != r.id]

        person.add_roles = AsyncMock(side_effect=_add_role)
        person.remove_roles = AsyncMock(side_effect=_rem_role)

        # ── 1. Successful check with no independent entitlement -> normal removal
        g1 = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="PlainTimedColor", duration_hours=1,
            item_type="temp_role", category=TO.CATEGORY_COLOR, role_id=998)
        self.assertTrue(g1["success"])
        self.assertIn(r_plain, person.roles)
        await self._expire(g1["entry_key"])

        self.assertIsNone(
            await TO.role_still_entitled(
                GUILD, USER, 998, exclude_entry_key=g1["entry_key"],
                bot=bot, member=person))
        stats1 = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats1, {"removed": 1, "kept": 0, "errors": []})
        person.remove_roles.assert_awaited_once()
        self.assertNotIn(r_plain, person.roles)
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(0,)])

        # ── 2. Timed Color + permanent Level role claim sharing the same role_id (999)
        person.remove_roles.reset_mock()
        execute("""
            INSERT INTO level_reward_claims
                (guild_id, user_id, reward_level, track, reward_ref,
                 payload_json, status, source, created_at)
            VALUES (?, ?, 10, 'role', '10', ?, 'fulfilled', 'xp', ?)
        """, (GUILD, USER, json.dumps({"role_id": 999}), TO.iso()))

        g2 = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="SharedLevelColor", duration_hours=1,
            item_type="temp_role", category=TO.CATEGORY_COLOR, role_id=999)
        self.assertTrue(g2["success"])
        self.assertIn(r_shared, person.roles)
        await self._expire(g2["entry_key"])

        # ── 3. Database/query failure during entitlement verification:
        # Break `level_reward_claims` in SQLite (simulating a failed query/missing
        # table) and verify:
        #   - `level_claim_role_entitled` and `role_still_entitled` raise
        #     `EntitlementCheckError` instead of returning None;
        #   - `cleanup_expired_holdings` does NOT remove the Discord role and
        #     does NOT delete the expired holding's retry marker;
        #   - `unequip_role` also refuses to remove the role while entitlement
        #     verification is failing.
        execute("ALTER TABLE level_reward_claims RENAME TO _broken_level_reward_claims")
        try:
            with self.assertRaises(TO.EntitlementCheckError):
                await TO.level_claim_role_entitled(
                    GUILD, USER, 999, bot=bot, member=person)
            with self.assertRaises(TO.EntitlementCheckError):
                await TO.role_still_entitled(
                    GUILD, USER, 999, exclude_entry_key=g2["entry_key"],
                    bot=bot, member=person)

            stats_fail = await TO.cleanup_expired_holdings(bot)
            self.assertEqual(stats_fail["removed"], 0)
            self.assertEqual(stats_fail["kept"], 1)
            self.assertEqual(len(stats_fail["errors"]), 1)
            self.assertIn("entitlement check failed", stats_fail["errors"][0])
            person.remove_roles.assert_not_awaited()
            self.assertIn(r_shared, person.roles,
                          "Discord role must stay when entitlement check fails")
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings"), [(1,)],
                "expired holding retry marker must stay when entitlement check fails")

            unequip_fail = await unequip_role(
                bot, GUILD, USER, "SharedLevelColor",
                entry_key=g2["entry_key"])
            self.assertFalse(unequip_fail["success"])
            person.remove_roles.assert_not_awaited()
            self.assertIn(r_shared, person.roles)
        finally:
            execute("ALTER TABLE _broken_level_reward_claims RENAME TO level_reward_claims")

        # Also verify that DB failures in `inventory_items` and `prestige_roles`
        # similarly raise `EntitlementCheckError` and keep the role + retry marker.
        execute("ALTER TABLE inventory_items RENAME TO _broken_inventory_items")
        try:
            with self.assertRaises(TO.EntitlementCheckError):
                await TO.role_still_entitled(
                    GUILD, USER, 999, exclude_entry_key=g2["entry_key"],
                    bot=bot, member=person)
            stats_inv_fail = await TO.cleanup_expired_holdings(bot)
            self.assertEqual(stats_inv_fail["removed"], 0)
            self.assertEqual(stats_inv_fail["kept"], 1)
            self.assertEqual(len(stats_inv_fail["errors"]), 1)
            person.remove_roles.assert_not_awaited()
        finally:
            execute("ALTER TABLE _broken_inventory_items RENAME TO inventory_items")

        execute("ALTER TABLE prestige_roles RENAME TO _broken_prestige_roles")
        try:
            with self.assertRaises(TO.EntitlementCheckError):
                await TO.member_managed_role_ids(
                    GUILD, USER, bot=bot, member=person)
        finally:
            execute("ALTER TABLE _broken_prestige_roles RENAME TO prestige_roles")

        # ── 4. Recovery on a later cleanup pass after the query failure is removed:
        # 4a: With the fulfilled Level role claim present, cleanup now succeeds,
        # retires the expired timed holding, reconciles `equipped_roles`, and
        # retains the Discord role on the member!
        stats_recovered_entitled = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(
            stats_recovered_entitled, {"removed": 1, "kept": 0, "errors": []})
        person.remove_roles.assert_not_awaited()
        self.assertIn(r_shared, person.roles,
                      "permanent Level role claim keeps the Discord role")
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(0,)])
        self.assertIsNone(await get_equipped(GUILD, USER))

        # 4b: When no independent entitlement exists and a transient query
        # failure is resolved on the next pass, the role and retry marker are
        # kept during the failure and cleanly removed on the recovery pass.
        execute("DELETE FROM level_reward_claims WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        g3 = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="SharedLevelColor", duration_hours=1,
            item_type="temp_role", category=TO.CATEGORY_COLOR, role_id=999)
        await self._expire(g3["entry_key"])

        execute("ALTER TABLE level_reward_claims RENAME TO _broken_level_reward_claims")
        try:
            stats_transient = await TO.cleanup_expired_holdings(bot)
            self.assertEqual(stats_transient["removed"], 0)
            self.assertEqual(stats_transient["kept"], 1)
            self.assertEqual(len(stats_transient["errors"]), 1)
            person.remove_roles.assert_not_awaited()
            self.assertIn(r_shared, person.roles)
            self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(1,)])
        finally:
            execute("ALTER TABLE _broken_level_reward_claims RENAME TO level_reward_claims")

        stats_final = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats_final, {"removed": 1, "kept": 0, "errors": []})
        person.remove_roles.assert_awaited_once()
        self.assertNotIn(r_shared, person.roles)
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(0,)])

    async def test_p1_paused_process_purchase_cannot_overwrite_operator_refund(self):
        """A live delivery owns the operation; timeout and refund cannot win.

        The old contract refunded during a live delivery and compensated later.
        Legacy late-delivery paths are still tested separately below.
        """
        import asyncio
        import cogs.shop as shop_mod
        item_id = shop_item(kind="custom", name="P1 Race Relic", price=300,
                            stock=2, duration_hours=24)
        inter, _, _, _ = purchase_ctx()
        entered, release = asyncio.Event(), asyncio.Event()
        real_deliver = shop_mod._deliver_purchase
        async def slow_delivery(*args, **kwargs):
            entered.set()
            await release.wait()
            return await real_deliver(*args, **kwargs)
        with patch.object(shop_mod, "_deliver_purchase", side_effect=slow_delivery):
            task = asyncio.create_task(process_purchase(inter, item_id))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                op_id, status, charged, reserved = rows(
                    "SELECT op_id,status,charged,stock_reserved FROM shop_purchase_operations")[0]
                self.assertEqual((status, charged, reserved), (TO.PURCHASE_DELIVERING,1,1))
                execute("UPDATE shop_purchase_operations SET created_at=datetime('now','-30 minutes') WHERE op_id=?", (op_id,))
                rec = await TO.reconcile_purchases(older_than_minutes=15)
                self.assertEqual(rec["uncertain"], 0)
                self.assertEqual((await TO.get_purchase(op_id))["status"], TO.PURCHASE_DELIVERING)
                direct = await TO.refund_purchase(op_id)
                self.assertFalse(direct["complete"], direct)
                result = await TO.resolve_purchase_operation(op_id, action="refund", confirmed=True)
                self.assertFalse(result["success"], result)
                self.assertEqual(rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?", (GUILD, USER)), [(8700,)])
                self.assertEqual(rows("SELECT current_stock FROM shop_items WHERE id=?", (item_id,)), [(1,)])
            finally:
                release.set()
                await asyncio.wait_for(task, 5)
        final = await TO.get_purchase(op_id)
        self.assertEqual(final["status"], TO.PURCHASE_DELIVERED)
        self.assertEqual(rows("SELECT COUNT(*) FROM purchase_history"), [(1,)])
        self.assertFalse((await TO.refund_purchase(op_id))["complete"])

    async def test_p2_ambiguous_vs_definite_discord_role_grant_in_helper_and_shop(self):
        """P2 regression: ambiguous `member.add_roles()` outcomes (timeout/transport
        or role observed on member) must return `uncertain=True` and never
        auto-refund, whereas definite 4xx rejections (`discord.Forbidden`) before
        role application follow the known-failure compensation path.
        """
        import asyncio
        import discord
        from utils.reward_engine import give_reward

        # ── 1. Lower-level helper: `grant_timed_product` & `give_reward`
        r_timed = role_stub(951, "AmbiguousTimedColor")
        _, person, bot, _ = purchase_ctx(granted_role=r_timed)

        async def _apply_then_timeout(role_obj, reason=None):
            if role_obj not in person.roles:
                person.roles.append(role_obj)
            raise asyncio.TimeoutError("Discord gateway/HTTP timed out after role apply")

        person.add_roles = AsyncMock(side_effect=_apply_then_timeout)
        res_timed_ambig = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="AmbiguousTimedColor",
            duration_hours=12, item_type="temp_role",
            category=TO.CATEGORY_COLOR, role_id=951)
        self.assertFalse(res_timed_ambig["success"])
        self.assertTrue(res_timed_ambig["uncertain"],
                        "timeout after role application must be uncertain=True")

        # Pure transport timeout even without local cache update must also be uncertain=True
        person.roles = []
        person.add_roles = AsyncMock(
            side_effect=TimeoutError("HTTP read timed out waiting for Discord"))
        res_perm_ambig = await give_reward(
            bot, GUILD, USER, "role", role_id=951,
            item_name="AmbiguousPermColor", source="shop")
        self.assertFalse(res_perm_ambig["success"])
        self.assertTrue(res_perm_ambig["uncertain"],
                        "transport timeout on add_roles must be uncertain=True")

        # Definite pre-application rejection (discord.Forbidden 403, role not on member)
        person.roles = []
        forbidden_exc = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"),
            {"code": 50013, "message": "Missing Permissions"})
        person.add_roles = AsyncMock(side_effect=forbidden_exc)
        res_timed_def = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="ForbiddenTimedColor",
            duration_hours=12, item_type="temp_role",
            category=TO.CATEGORY_COLOR, role_id=951)
        self.assertFalse(res_timed_def["success"])
        self.assertFalse(res_timed_def["uncertain"],
                         "definite 403 Forbidden before role apply must be uncertain=False")

        res_perm_def = await give_reward(
            bot, GUILD, USER, "role", role_id=951,
            item_name="ForbiddenPermColor", source="shop")
        self.assertFalse(res_perm_def["uncertain"],
                         "definite 403 Forbidden in give_reward must be uncertain=False")
        # PATCH 5: a definite rejection is a settled failure, so the ownership
        # is NOT rolled back. The permanent role stays in the Inventory,
        # unequipped, and the result says exactly that - it never claims the
        # role is on the member (it is not) and never reports uncertainty.
        self.assertTrue(res_perm_def["success"], res_perm_def)
        self.assertFalse(res_perm_def["equipped"], res_perm_def)
        self.assertTrue(res_perm_def["keep_unequipped"], res_perm_def)
        self.assertEqual(person.roles, [])
        self.assertEqual(
            rows("SELECT item_name, item_type FROM inventory_items "
                 "WHERE item_name='ForbiddenPermColor'"),
            [("ForbiddenPermColor", "role")])
        self.assertIn("was purchased", res_perm_def["warning"])

        # ── 2. Propagation through Shop `process_purchase`:
        # 2a. Ambiguous timeout during timed Color purchase -> parked as `uncertain`, NOT refunded.
        execute("DELETE FROM inventory_items WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        timed_id = shop_item(
            kind="color", name="ShopTimedAmber", price=250, stock=3,
            role_id=952, duration_hours=24)
        r_shop_timed = role_stub(952, "ShopTimedAmber")
        inter_ambig, person_ambig, _, _ = purchase_ctx(granted_role=r_shop_timed)

        async def _shop_apply_then_timeout(role_obj, reason=None):
            person_ambig.roles.append(role_obj)
            raise asyncio.TimeoutError("Timed out after Discord applied role")

        person_ambig.add_roles = AsyncMock(side_effect=_shop_apply_then_timeout)
        await process_purchase(inter_ambig, timed_id)

        op_ambig = rows("SELECT status, charged, refunded, stock_reserved, stock_returned "
                        "FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1")[0]
        self.assertEqual(op_ambig, (TO.PURCHASE_UNCERTAIN, 1, 0, 1, 0),
                         "ambiguous add_roles must park purchase as uncertain without refunding")
        self.assertEqual(
            rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                 (GUILD, USER)), [(8750,)])
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?",
                 (timed_id,)), [(2,)])
        self.assertIn("Purchase needs a check", reply_text(inter_ambig))

        # 2b. Definite 403 Forbidden rejection during timed Color purchase -> `failed` + auto-refunded.
        inter_def, person_def, _, _ = purchase_ctx(granted_role=r_shop_timed)
        person_def.add_roles = AsyncMock(side_effect=forbidden_exc)
        await process_purchase(inter_def, timed_id)
        op_def = rows("SELECT status, charged, refunded, stock_reserved, stock_returned "
                      "FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1")[0]
        self.assertEqual(op_def, (TO.PURCHASE_FAILED, 1, 1, 1, 1),
                         "definite 403 rejection must compensate money and stock")
        self.assertEqual(
            rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                 (GUILD, USER)), [(8750,)],
            "second attempt refunded its 250 charge back to 8750")
        self.assertEqual(
            rows("SELECT current_stock FROM shop_items WHERE id=?",
                 (timed_id,)), [(2,)],
            "second attempt returned its reserved stock unit back to 2")
        self.assertIn("Purchase not completed", reply_text(inter_def))

    async def test_p2_level_reversal_entitlement_check_fails_safely_on_locked_db(self):
        """P2 regression: when `timed_holdings` raises `OperationalError('database is locked')`
        during `_role_granted_elsewhere`, `reconcile_level_drop` must retain the
        Discord role, record the reversal as `outstanding`, preserve the claim
        row, and recover cleanly on subsequent passes.
        """
        import aiosqlite
        from utils import level_claims, level_ops

        await level_claims.ensure_tables()
        r_lvl = role_stub(777, "SharedLevelAndTimedRole")
        _, person, bot, server = purchase_ctx(granted_role=r_lvl)
        person.guild = server

        async def _add_role(r, reason=None):
            if r not in person.roles:
                person.roles.append(r)

        async def _rem_role(r, reason=None):
            person.roles = [x for x in person.roles if x.id != r.id]

        person.add_roles = AsyncMock(side_effect=_add_role)
        person.remove_roles = AsyncMock(side_effect=_rem_role)

        # Member owns a live timed holding for role 777 AND an admin-created
        # fulfilled Level 10 role claim for the same role 777, now dropped to Level 5.
        granted_th = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="TimedCrown", duration_hours=24,
            item_type="temp_role", category=TO.CATEGORY_COLOR, role_id=777)
        self.assertTrue(granted_th["success"])
        self.assertIn(r_lvl, person.roles)

        execute("UPDATE levels SET xp = 100, level = 5 WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        claim_id = execute("""
            INSERT INTO level_reward_claims
                (guild_id, user_id, reward_level, track, reward_ref,
                 payload_json, status, source, operation_id, created_at, fulfilled_at)
            VALUES (?, ?, 10, 'role', '777', ?, 'fulfilled', 'setxp', 'op-admin-grant', ?, ?)
        """, (GUILD, USER, json.dumps({"role_id": 777}), TO.iso(), TO.iso()))

        # Pass 1: inject `OperationalError("database is locked")` on the
        # `timed_holdings` query inside `_role_granted_elsewhere`.
        real_execute = aiosqlite.Connection.execute

        async def _locked_timed_holdings(conn, sql, *args, **kwargs):
            # Column list tracks utils/level_claims._role_granted_elsewhere,
            # which now also selects `item_type` so it can recognise a durable
            # role-retention obligation. The assertions below are unchanged:
            # a failed entitlement check must still fail CLOSED.
            if "FROM timed_holdings" in str(sql) and \
                    "SELECT id, item_type, item_name, expires_at" in str(sql):
                raise aiosqlite.OperationalError("database is locked")
            return await real_execute(conn, sql, *args, **kwargs)

        with patch.object(aiosqlite.Connection, "execute", new=_locked_timed_holdings):
            rep_locked = await level_claims.reconcile_level_drop(
                GUILD, USER, 5, operation_id="op-drop-1", member=person,
                reason="test level drop under locked timed_holdings")

        # Role must NOT be removed, claim must NOT be deleted, and reversal must be `outstanding`.
        person.remove_roles.assert_not_awaited()
        self.assertIn(r_lvl, person.roles)
        self.assertEqual(
            rows("SELECT status FROM level_reward_claims WHERE id=?", (claim_id,)),
            [("fulfilled",)],
            "claim row must survive when entitlement verification fails")
        rev_rows = rows(
            "SELECT status, reason FROM reward_reversals WHERE claim_id=?",
            (claim_id,))
        self.assertEqual(len(rev_rows), 1)
        self.assertEqual(rev_rows[0][0], level_ops.STATUS_OUTSTANDING)
        self.assertIn("database is locked", rev_rows[0][1])
        self.assertEqual(len(rep_locked["role_failures"]), 1)

        # Pass 2: DB lock clears while the independent timed holding is still live.
        # The role stays on the member because the live timed holding justifies it.
        rep_live_holding = await level_claims.reconcile_level_drop(
            GUILD, USER, 5, operation_id="op-drop-2", member=person,
            reason="retry while timed holding is still live")
        person.remove_roles.assert_not_awaited()
        self.assertIn(r_lvl, person.roles)
        self.assertEqual(
            rows("SELECT status FROM level_reward_claims WHERE id=?", (claim_id,)),
            [("fulfilled",)])
        self.assertTrue(
            any("timed holding 'TimedCrown'" in item.get("reason", "")
                for item in rep_live_holding["kept_unresolved"]),
            str(rep_live_holding["kept_unresolved"]))

        # Pass 3: after the timed holding expires and is cleaned up (no other
        # entitlement exists), a subsequent retry reverses the role and deletes the claim.
        await TO.delete_timed_holding(granted_th["entry_key"])
        rep_clean = await level_claims.reconcile_level_drop(
            GUILD, USER, 5, operation_id="op-drop-3", member=person,
            reason="retry after timed holding expired")
        person.remove_roles.assert_awaited_once()
        self.assertNotIn(r_lvl, person.roles)
        self.assertEqual(
            rows("SELECT COUNT(*) FROM level_reward_claims WHERE id=?", (claim_id,)),
            [(0,)],
            "claim row is deleted once the role is cleanly reversed with no other entitlement")
        self.assertEqual(
            rows("SELECT status FROM reward_reversals WHERE claim_id=?", (claim_id,)),
            [(level_ops.STATUS_APPLIED,)])
        self.assertEqual(len(rep_clean["reversed"]["role"]), 1)

    async def test_p3_booster_level_without_fabricating_member_count_and_p5_equip_swap(self):
        """P3 & P5 regression:
        1. When `member` is a standard `discord.Member`-like object without a
           per-member `premium_subscription_count` attribute (even if the guild
           has `premium_subscription_count=14`), `_booster_level_for` does not
           infer from the guild count, protects level-1 booster roles, does not
           fabricate entitlement to unheld level-2 roles, and retains level-2
           booster roles already worn by an active booster.
        2. If `remove_roles(old_role)` fails transiently during
           `swap_and_record_equipped`, timed-holding ownership and subsequent
           expiry cleanup remain consistent.
        """
        execute("""
            INSERT OR REPLACE INTO boost_config
                (guild_id, enabled, boost1_role_id, boost2_role_id)
            VALUES (?, 1, 961, 962)
        """, (GUILD,))
        execute("""
            INSERT INTO boost_color_roles (guild_id, role_id, role_name, requires_boost_level)
            VALUES (?, 963, 'BoostPink', 1), (?, 964, 'BoostGold', 2)
        """, (GUILD, GUILD))

        _, person, bot, server = purchase_ctx()
        server.premium_subscription_count = 14
        # Ensure `person` has NO `premium_subscription_count` attribute, matching `discord.Member`.
        if hasattr(person, "premium_subscription_count"):
            delattr(person, "premium_subscription_count")
        person.premium_since = TO.utcnow()
        person.roles = []

        self.assertEqual(TO._booster_level_for(person), (1, False))
        managed_unworn = await TO.member_managed_role_ids(
            GUILD, USER, bot=bot, member=person)
        self.assertIn(961, managed_unworn)
        self.assertIn(963, managed_unworn)
        self.assertNotIn(962, managed_unworn,
                         "must not infer 2x boost from guild.premium_subscription_count")
        self.assertNotIn(964, managed_unworn)

        # When the active booster is already wearing boost2_role_id (962) or
        # level-2 boost color (964) on Discord, it is retained while boosting.
        person.roles = [role_stub(962, "Boost2"), role_stub(964, "BoostGold")]
        managed_worn = await TO.member_managed_role_ids(
            GUILD, USER, bot=bot, member=person)
        self.assertIn(962, managed_worn)
        self.assertIn(964, managed_worn)

        # Once the member stops boosting (`premium_since = None`), neither is retained.
        person.premium_since = None
        managed_after_unboost = await TO.member_managed_role_ids(
            GUILD, USER, bot=bot, member=person)
        self.assertNotIn(961, managed_after_unboost)
        self.assertNotIn(962, managed_after_unboost)
        self.assertNotIn(963, managed_after_unboost)
        self.assertNotIn(964, managed_after_unboost)

        # ── P5: Fault injection in `swap_and_record_equipped` when `remove_roles(old_role)` fails
        r_first = role_stub(965, "FirstTimedRole")
        r_second = role_stub(966, "SecondTimedRole")
        _, person2, bot2, server2 = purchase_ctx()
        roles_map = {965: r_first, 966: r_second}
        server2.get_role = lambda rid: roles_map.get(int(rid))

        async def _add_role2(r, reason=None):
            if r not in person2.roles:
                person2.roles.append(r)

        person2.add_roles = AsyncMock(side_effect=_add_role2)

        g1 = await TO.grant_timed_product(
            bot2, GUILD, USER, item_name="FirstTimedRole", duration_hours=1,
            item_type="temp_role", category=TO.CATEGORY_COLOR, role_id=965)
        self.assertTrue(g1["success"])
        self.assertIn(r_first, person2.roles)

        # Inject a transient Discord error on `remove_roles` during the second
        # grant's swap. The swap is REFUSED: the old slot is not overwritten
        # (so the member never loses a role the slot still records), the role
        # this grant added is taken back, and the holding stays owned but is
        # reported as not equipped.
        async def _fail_old_only(role_obj, reason=None):
            # Only the OLD role's removal fails; the compensation for the role
            # this grant added still works, so the test can tell the two apart.
            if role_obj.id == r_first.id:
                raise RuntimeError("Transient Discord 502 removing old role")
            person2.roles = [r for r in person2.roles if r.id != role_obj.id]

        person2.remove_roles = AsyncMock(side_effect=_fail_old_only)
        g2 = await TO.grant_timed_product(
            bot2, GUILD, USER, item_name="SecondTimedRole", duration_hours=24,
            item_type="temp_role", category=TO.CATEGORY_COLOR, role_id=966)
        self.assertTrue(g2["success"])
        self.assertFalse(g2["equipped"], g2)
        self.assertIsNotNone(g2["equip_warning"])
        self.assertEqual((await get_equipped(GUILD, USER))["entry_key"],
                         g1["entry_key"])
        self.assertIn(r_first, person2.roles)
        self.assertNotIn(r_second, person2.roles)
        # Ownership of the second purchase was never rolled back.
        self.assertIsNotNone(await TO.get_timed_holding(g2["entry_key"]))

        # When `g1` expires and the transient Discord error clears,
        # `cleanup_expired_holdings` removes `r_first` from Discord and deletes
        # `g1`; the un-equipped second holding is untouched.
        async def _clean_remove(role_obj, reason=None):
            person2.roles = [r for r in person2.roles if r.id != role_obj.id]

        person2.remove_roles = AsyncMock(side_effect=_clean_remove)
        await self._expire(g1["entry_key"])
        stats = await TO.cleanup_expired_holdings(bot2)
        self.assertEqual(stats, {"removed": 1, "kept": 0, "errors": []})
        self.assertNotIn(r_first, person2.roles)
        self.assertIsNone(await get_equipped(GUILD, USER))
        self.assertIsNotNone(await TO.get_timed_holding(g2["entry_key"]))

    async def test_f1_temp_role_cleanup_respects_entitlement_and_fails_safe(self):
        """Priority 1 (F1) regression:
        (a) Expired legacy `temp_roles` row + active entitlement (`timed_holdings`)
            -> retain Discord role, keep active `timed_holdings` row and its
               `equipped_roles` slot, delete expired `temp_roles` row.
        (b) Expired legacy `temp_roles` row + no remaining entitlement
            -> remove Discord role, clean up expired legacy `temp_role` inventory
               item and equipped slot, delete expired `temp_roles` row.
        (c) Entitlement/DB check failure -> retain Discord role and preserve
            the expired `temp_roles` row for retry.
        """
        from cogs.shop import Shop

        r701 = role_stub(701, "Crimson")
        _, person, bot, server = purchase_ctx(granted_role=r701, roles_held=(r701,))
        server.get_role = lambda rid: r701 if int(rid) == 701 else None

        async def _remove_role(r, reason=None):
            person.roles = [x for x in person.roles if x.id != r.id]

        person.remove_roles = AsyncMock(side_effect=_remove_role)

        # (a) Expired legacy temp_roles row + active timed_holdings row for role 701
        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="Crimson", duration_hours=24,
            item_type="temp_role", category=TO.CATEGORY_COLOR, role_id=701)
        self.assertTrue(granted["success"])
        past_iso = (TO.utcnow() - timedelta(hours=2)).isoformat()
        execute(
            "INSERT INTO temp_roles (guild_id, user_id, role_id, expires_at, source) "
            "VALUES (?, ?, 701, ?, 'legacy')",
            (GUILD, USER, past_iso))

        shop_cog = Shop.__new__(Shop)
        shop_cog.bot = bot

        # (c) First inject an entitlement-check failure: role must be retained AND
        # the expired temp_roles row must remain in place for retry.
        real_entitled = TO.role_still_entitled

        async def _broken_entitled(*args, **kwargs):
            raise TO.EntitlementCheckError("simulated DB lock in role_still_entitled")

        TO.role_still_entitled = _broken_entitled
        try:
            await Shop.temp_role_cleanup.coro(shop_cog)
        finally:
            TO.role_still_entitled = real_entitled

        person.remove_roles.assert_not_awaited()
        self.assertIn(r701, person.roles)
        self.assertEqual(
            rows("SELECT COUNT(*) FROM temp_roles WHERE guild_id=? AND user_id=? AND role_id=701",
                 (GUILD, USER)),
            [(1,)],
            "retryable temp_roles row must survive when entitlement check fails")

        # Now run (a) with normal entitlement check: active timed_holdings row
        # entitles role 701, so Discord role and equipped slot stay intact while
        # the expired temp_roles row is cleaned up.
        await Shop.temp_role_cleanup.coro(shop_cog)
        person.remove_roles.assert_not_awaited()
        self.assertIn(r701, person.roles)
        self.assertEqual(
            rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=701",
                 (GUILD, USER)),
            [(1,)])
        self.assertEqual(
            rows("SELECT COUNT(*) FROM temp_roles WHERE guild_id=? AND user_id=? AND role_id=701",
                 (GUILD, USER)),
            [(0,)])
        eq_now = await get_equipped(GUILD, USER)
        self.assertIsNotNone(eq_now)
        self.assertEqual(eq_now["entry_key"], granted["entry_key"])

        # (b) Delete the timed holding so NO entitlement remains, insert a fresh
        # expired legacy temp_roles row + expired legacy temp_role inventory item,
        # and verify temp_role_cleanup removes the Discord role and cleans up.
        await TO.delete_timed_holding(granted["entry_key"])
        execute("DELETE FROM equipped_roles WHERE guild_id=? AND user_id=?", (GUILD, USER))
        execute(
            "INSERT INTO inventory_items (guild_id, user_id, item_name, item_type, quantity, metadata, source) "
            "VALUES (?, ?, 'LegacyTempCrimson', 'temp_role', 1, ?, 'legacy')",
            (GUILD, USER, json.dumps({"role_id": 701, "expires_at": past_iso})))
        inv_id = rows(
            "SELECT id FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='LegacyTempCrimson'",
            (GUILD, USER))[0][0]
        execute(
            "INSERT OR REPLACE INTO equipped_roles (guild_id, user_id, item_name, role_id, entry_key) "
            "VALUES (?, ?, 'LegacyTempCrimson', 701, ?)",
            (GUILD, USER, f"i:{inv_id}"))
        execute(
            "INSERT INTO temp_roles (guild_id, user_id, role_id, expires_at, source) "
            "VALUES (?, ?, 701, ?, 'legacy')",
            (GUILD, USER, past_iso))

        await Shop.temp_role_cleanup.coro(shop_cog)
        person.remove_roles.assert_awaited_once()
        self.assertNotIn(r701, person.roles)
        self.assertEqual(
            rows("SELECT COUNT(*) FROM temp_roles WHERE guild_id=? AND user_id=? AND role_id=701",
                 (GUILD, USER)),
            [(0,)])
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE id=?", (inv_id,)),
            [(0,)])
        self.assertIsNone(await get_equipped(GUILD, USER))

    async def test_priority2a_late_delivery_after_refund_rolls_back_all_product_types(self):
        """Priority 2A regression:
        When an operator refunds an operation while `_deliver_purchase()` is in
        flight (so `claim_purchase_transition(..., to_status=PURCHASE_DELIVERED)`
        returns `False` in `process_purchase`), late-delivered goods are rolled
        back for:
          1. Timed Color / timed holding (removes holding, equip slot, and Discord
             role when unentitled; retains Discord role when another active
             entitlement still requires it).
          2. Permanent role (restores `inventory_items`, clears equip slot, and
             removes Discord role when unentitled; retains Discord role when
             an independent entitlement requires it).
          3. Potion, Title, and permanent custom Item (removes the +1 unit added
             by the late delivery without touching pre-existing units or
             consuming level-reward `reward_grants` provenance).
        """
        import cogs.shop as shop_mod
        from utils import level_ops

        await level_ops.ensure_tables()
        r_timed = role_stub(701, "Crimson")
        r_perm = role_stub(702, "Knight")
        roles_map = {701: r_timed, 702: r_perm}
        start_bal = rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?", (GUILD, USER))[0][0]

        real_deliver = shop_mod._deliver_purchase

        async def _deliver_then_operator_refund(*args, **kwargs):
            op_row = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0]
            op_id = op_row[0]
            # Model an in-flight worker from the pre-delivering protocol: it wrote
            # neither a delivery intent nor the provenance marker. Late-delivery
            # recovery remains required for such legacy operations.
            execute("UPDATE shop_purchase_operations SET status='pending', "
                    "delivery_intent=NULL, provenance_tracked=0 WHERE op_id=?", (op_id,))
            await TO.claim_purchase_transition(
                op_id, from_statuses=(TO.PURCHASE_PENDING,),
                to_status=TO.PURCHASE_UNCERTAIN, detail="operator timeout")
            await TO.resolve_purchase_operation(
                op_id, action="refund", confirmed=True,
                note="refunded before late delivery returned")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        shop_mod._deliver_purchase = _deliver_then_operator_refund
        try:
            # 1a. Timed Color with NO other entitlement -> holding deleted AND Discord role removed
            color_id = shop_item(
                "color", price=100, name="LateCrimson",
                role_id=701, duration_hours=24, stock=5)
            itx, person, bot, server = purchase_ctx(granted_role=r_timed)
            server.get_role = lambda rid: roles_map.get(int(rid))

            async def _add_r(r, reason=None):
                if r not in person.roles:
                    person.roles.append(r)

            async def _rem_r(r, reason=None):
                person.roles = [x for x in person.roles if x.id != r.id]

            person.add_roles = AsyncMock(side_effect=_add_r)
            person.remove_roles = AsyncMock(side_effect=_rem_r)

            await process_purchase(itx, color_id)
            self.assertEqual(
                rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?", (GUILD, USER))[0][0],
                start_bal,
                "buyer refunded")
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=701",
                     (GUILD, USER)),
                [(0,)],
                "late timed holding removed")
            self.assertNotIn(r_timed, person.roles,
                             "late Discord role removed when no other entitlement exists")
            self.assertIsNone(await get_equipped(GUILD, USER))

            # 1b. Timed Color WITH an independent active timed holding for role 701 -> retain Discord role!
            indep = await TO.grant_timed_product(
                bot, GUILD, USER, item_name="IndependentCrimson", duration_hours=48,
                item_type="temp_role", category=TO.CATEGORY_COLOR, role_id=701)
            self.assertTrue(indep["success"])
            self.assertIn(r_timed, person.roles)
            itx2, _, _, _ = purchase_ctx()
            itx2.user = person
            itx2.guild = server
            itx2.client = bot
            await process_purchase(itx2, color_id)
            self.assertEqual(
                rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?", (GUILD, USER))[0][0],
                start_bal)
            self.assertIn(r_timed, person.roles,
                          "independent entitlement must keep Discord role 701 on member")
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=701",
                     (GUILD, USER)),
                [(1,)],
                "independent timed holding preserved")
            await TO.delete_timed_holding(indep["entry_key"])
            person.roles = []

            # 2. Permanent role with NO prior entitlement -> inventory row deleted, equip cleared, Discord role removed
            perm_id = shop_item(
                "role", price=200, name="LateKnight",
                role_id=702, duration_hours=None, stock=5)
            itx3, _, _, _ = purchase_ctx()
            itx3.user = person
            itx3.guild = server
            itx3.client = bot
            await process_purchase(itx3, perm_id)
            self.assertEqual(
                rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?", (GUILD, USER))[0][0],
                start_bal,
                "buyer refunded")
            self.assertEqual(
                rows("SELECT COUNT(*) FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='LateKnight' AND quantity > 0",
                     (GUILD, USER)),
                [(0,)],
                "late permanent role removed from inventory_items")
            self.assertNotIn(r_perm, person.roles,
                             "late permanent role removed from Discord member")
            self.assertIsNone(await get_equipped(GUILD, USER))

            # 3. Potion, Title, and permanent custom Item -> +1 unit rolled back,
            #    preserving pre-existing stack and level-reward provenance!
            execute(
                "INSERT INTO inventory_items (guild_id, user_id, item_name, item_type, quantity, source) "
                "VALUES (?, ?, 'LatePotion', 'potion', 2, 'level_claim')",
                (GUILD, USER))
            execute(
                "INSERT INTO reward_grants (grant_id, guild_id, user_id, claim_id, reward_level, track, kind, item_name, quantity, remaining_quantity, operation_id, created_at) "
                "VALUES ('grant-pot-1', ?, ?, 901, 5, 'shop', 'inventory', 'LatePotion', 2, 2, 'op-lvl-1', '2026-01-01T00:00:00+00:00')",
                (GUILD, USER))

            potion_id = shop_item(
                "potion", price=150, name="LatePotion",
                duration_hours=2, multiplier=2.0, stock=5)
            title_id = shop_item(
                "title", price=150, name="LateTitle", stock=5)
            custom_id = shop_item(
                "custom", price=150, name="LateRelic", stock=5)

            for pid in (potion_id, title_id, custom_id):
                itx_item, _, _, _ = purchase_ctx()
                itx_item.user = person
                itx_item.guild = server
                itx_item.client = bot
                await process_purchase(itx_item, pid)

            self.assertEqual(
                rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?", (GUILD, USER))[0][0],
                start_bal,
                "buyer refunded after all 3 late item deliveries")
            self.assertEqual(
                rows("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='LatePotion'",
                     (GUILD, USER)),
                [(2,)],
                "pre-existing 2x LatePotion stack preserved without keeping the late +1 unit")
            self.assertEqual(
                rows("SELECT remaining_quantity, unattributed FROM reward_grants WHERE grant_id='grant-pot-1'"),
                [(2, 0)],
                "level-reward provenance remaining_quantity is untouched by late-shop rollback")
            self.assertEqual(
                rows("SELECT COUNT(*) FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name IN ('LateTitle', 'LateRelic') AND quantity > 0",
                     (GUILD, USER)),
                [(0,)],
                "late Title and custom Item rows removed when no prior stack existed")
        finally:
            shop_mod._deliver_purchase = real_deliver

    async def test_priority2b_compensate_failed_purchase_never_falsely_claims_refund_when_claim_lost(self):
        """Priority 2B + Audit Fix 6 regression:
        1. When `_compensate_failed_purchase()` loses its `pending -> failed`
           transition claim because the operation was already moved to `uncertain`
           with `refunded=0`, the buyer is NEVER told that their payment was
           returned AND is NEVER told that `uncertain` is retried automatically;
           instead 'Manual review required' explains the real status.
        2. When an operation is in `failed` with `refunded=0` (incomplete refund),
           'Refund pending' explains that reconciliation retries it automatically.
        3. When the operation was already refunded (`refunded=1, status='refunded'`),
           the message accurately reflects the committed refund.
        4. When a `free` item's stock reservation (`stock_reserved=1, stock_returned=0`)
           remains held (either in `failed` or `uncertain`), the message does NOT
           describe the purchase as simply cancelled without noting the held stock
           reservation.
        """
        from cogs.shop import _compensate_failed_purchase

        # Case 1: Paid operation moved to `uncertain` (refunded=0) -> Manual review required (NOT auto-retried)
        itx1, _, _, _ = purchase_ctx()
        op_uncertain = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name="Starlight", currency="balance", amount=250)
        await TO.update_purchase(op_uncertain, charged=1, stock_reserved=1)
        await TO.claim_purchase_transition(
            op_uncertain, from_statuses=(TO.PURCHASE_PENDING,),
            to_status=TO.PURCHASE_UNCERTAIN, detail="reconcile parked as uncertain")

        await _compensate_failed_purchase(
            itx1, op_id=op_uncertain,
            delivery={"success": False, "uncertain": False, "error": "Role not found"},
            name="Starlight", pay_amount=250, pay_currency="balance", free=False)

        embed1 = itx1.response.send_message.await_args.kwargs["embed"]
        self.assertNotIn("payment was returned", embed1.description)
        self.assertIn("has not been returned yet", embed1.description)
        self.assertTrue(
            any(f.name == "Manual review required" for f in embed1.fields),
            "uncertain operation must report Manual review required")
        self.assertFalse(
            any("retried automatically" in (f.value or "") for f in embed1.fields),
            "must never claim uncertain operations are retried automatically")

        # Case 2: Paid operation in `failed` with `refunded=0` -> Refund pending (auto-retried by reconcile_purchases)
        itx_failed, _, _, _ = purchase_ctx()
        op_failed_pending = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name="Starlight", currency="balance", amount=250)
        await TO.update_purchase(op_failed_pending, charged=1, stock_reserved=0)
        await TO.claim_purchase_transition(
            op_failed_pending, from_statuses=(TO.PURCHASE_PENDING,),
            to_status=TO.PURCHASE_FAILED, detail="refund_purchase interrupted")

        await _compensate_failed_purchase(
            itx_failed, op_id=op_failed_pending,
            delivery={"success": False, "uncertain": False, "error": "Role not found"},
            name="Starlight", pay_amount=250, pay_currency="balance", free=False)

        embed_failed = itx_failed.response.send_message.await_args.kwargs["embed"]
        self.assertIn("has not been returned yet", embed_failed.description)
        self.assertTrue(
            any(f.name == "Refund pending" and "retried automatically" in f.value
                for f in embed_failed.fields),
            "failed operation with refunded=0 is retried automatically by reconcile_purchases")

        # Case 3: Operation already refunded by operator (`status='refunded', refunded=1`)
        itx2, _, _, _ = purchase_ctx()
        op_refunded = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name="Starlight", currency="balance", amount=250)
        await TO.update_purchase(op_refunded, charged=1, stock_reserved=0)
        await TO.claim_purchase_transition(
            op_refunded, from_statuses=(TO.PURCHASE_PENDING,),
            to_status=TO.PURCHASE_FAILED, detail="already failed")
        await TO.refund_purchase(op_refunded)

        await _compensate_failed_purchase(
            itx2, op_id=op_refunded,
            delivery={"success": False, "uncertain": False, "error": "Role not found"},
            name="Starlight", pay_amount=250, pay_currency="balance", free=False)

        embed2 = itx2.response.send_message.await_args.kwargs["embed"]
        self.assertIn("payment was returned", embed2.description)
        self.assertFalse(
            any(f.name in ("Refund pending", "Manual review required") for f in embed2.fields),
            "no pending/review warning when refund is already committed")

        # Case 4a: Free item whose stock reservation remains held in `uncertain`
        itx_free_unc, _, _, _ = purchase_ctx()
        op_free_unc = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name="FreeGift", currency="balance", amount=0)
        await TO.update_purchase(op_free_unc, charged=0, stock_reserved=1, stock_returned=0)
        await TO.claim_purchase_transition(
            op_free_unc, from_statuses=(TO.PURCHASE_PENDING,),
            to_status=TO.PURCHASE_UNCERTAIN, detail="parked with stock held")

        await _compensate_failed_purchase(
            itx_free_unc, op_id=op_free_unc,
            delivery={"success": False, "uncertain": False, "error": "Role not found"},
            name="FreeGift", pay_amount=0, pay_currency="balance", free=True)

        embed_free_unc = itx_free_unc.response.send_message.await_args.kwargs["embed"]
        self.assertIn("stock reservation is still held", embed_free_unc.description)
        self.assertTrue(
            any(f.name == "Manual review required" for f in embed_free_unc.fields),
            "free item in uncertain with held stock must require manual review")

        # Case 4b: Free item whose stock reservation remains held in `failed`
        itx_free_fail, _, _, _ = purchase_ctx()
        op_free_fail = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name="FreeGift", currency="balance", amount=0)
        await TO.update_purchase(op_free_fail, charged=0, stock_reserved=1, stock_returned=0)
        await TO.claim_purchase_transition(
            op_free_fail, from_statuses=(TO.PURCHASE_PENDING,),
            to_status=TO.PURCHASE_FAILED, detail="stock restore failed")

        await _compensate_failed_purchase(
            itx_free_fail, op_id=op_free_fail,
            delivery={"success": False, "uncertain": False, "error": "Role not found"},
            name="FreeGift", pay_amount=0, pay_currency="balance", free=True)

        embed_free_fail = itx_free_fail.response.send_message.await_args.kwargs["embed"]
        self.assertIn("stock reservation is still held", embed_free_fail.description)
        self.assertTrue(
            any(f.name == "Stock release pending" for f in embed_free_fail.fields),
            "free item in failed with held stock must report Stock release pending")

    async def test_priority3_level_test_reset_timed_holding_and_entitlement_failure_lease_cleanup(self):
        """Priority 3 regression for `utils/level_test_reset.py`:
        1. `inspect_member()` / `reset_member()` recognizes an unexpired
           `timed_holdings` row as a competing role grant (`roles_left_on_member`),
           preserving the Discord role on the member.
        2. When an entitlement check fails during `rollback_xp_operation(apply=True)`
           or `reset_member(apply=True)`, the role is NOT removed, the per-member
           lease in `level_op_locks` is released (`finally: release_lock`),
           `rolled_back` remains 0, and a subsequent retry succeeds cleanly.
        """
        import utils.level_test_reset as reset_mod
        from utils import level_claims, level_ops
        from utils.level_test_reset import inspect_member, reset_member, rollback_xp_operation

        await level_claims.ensure_tables()
        await level_ops.ensure_tables()

        r_shared = role_stub(980, "SharedTimedAndLevelRole")
        _, person, bot, server = purchase_ctx(granted_role=r_shared, roles_held=(r_shared,))
        person.guild = server
        server.get_role = lambda rid: r_shared if int(rid) == 980 else None

        async def _rem_role(r, reason=None):
            person.roles = [x for x in person.roles if x.id != r.id]

        person.remove_roles = AsyncMock(side_effect=_rem_role)

        # Grant an active timed holding for role 980 AND a fulfilled level role claim for role 980
        th = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="TimedHalo", duration_hours=24,
            item_type="temp_role", category=TO.CATEGORY_COLOR, role_id=980)
        self.assertTrue(th["success"])
        self.assertIn(r_shared, person.roles)

        execute("INSERT OR REPLACE INTO levels (guild_id, user_id, xp, level) VALUES (?, ?, 5000, 10)",
                (GUILD, USER))
        op_mut = "xp_set-test-p3"
        await level_ops.record_xp_mutation(
            guild_id=GUILD, user_id=USER, source="setxp", actor_id=999,
            reason="grant level 10", xp_before=0, xp_after=5000,
            level_before=0, level_after=10, crossings=[10], operation_id=op_mut)
        execute("""
            INSERT INTO level_reward_claims
                (guild_id, user_id, reward_level, track, reward_ref, payload_json,
                 status, created_at, fulfilled_at, source, operation_id)
            VALUES (?, ?, 10, 'role', '980', ?, 'fulfilled',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00',
                    'setxp', ?)
        """, (GUILD, USER, json.dumps({"role_id": 980}), op_mut))

        # 1. `inspect_member` sees the unexpired `timed_holdings` row in `role_other_grants`
        preview = await inspect_member(GUILD, USER)
        self.assertEqual(preview["plan"]["remove_discord_roles"], [])
        self.assertEqual(
            [r["role_id"] for r in preview["plan"]["roles_left_on_member"]],
            [980])

        # 2a. Fault-inject `EntitlementCheckError` in `_role_granted_elsewhere` during
        # `rollback_xp_operation(..., apply=True)` and verify lease cleanup + retryability!
        real_elsewhere = level_claims._role_granted_elsewhere

        async def _failing_elsewhere(*args, **kwargs):
            raise TO.EntitlementCheckError("simulated DB lock checking role entitlements")

        level_claims._role_granted_elsewhere = _failing_elsewhere
        try:
            with self.assertRaises(TO.EntitlementCheckError):
                await rollback_xp_operation(
                    GUILD, USER, operation_id=op_mut, apply=True,
                    reversed_by=999, reason="rollback with entitlement error",
                    member=person)
        finally:
            level_claims._role_granted_elsewhere = real_elsewhere

        person.remove_roles.assert_not_awaited()
        self.assertIn(r_shared, person.roles)
        self.assertEqual(
            rows("SELECT COUNT(*) FROM level_op_locks WHERE guild_id=? AND user_id=?",
                 (GUILD, USER)),
            [(0,)],
            "per-member lease in level_op_locks must be released on rollback_xp_operation failure")
        self.assertEqual(
            rows("SELECT rolled_back FROM xp_mutations WHERE operation_id=?", (op_mut,)),
            [(0,)],
            "xp_mutation must remain un-rolled-back so retry is allowed")

        # 2b. Exercise `reset_member(..., apply=True)` and `rollback_xp_operation(..., apply=True)`
        # when `ops.open_operation` raises right after `ops.acquire_lock`, proving the
        # lease-cleanup fix releases the per-member lock in `level_op_locks`!
        real_open_op = level_ops.open_operation
        open_op_calls = {"n": 0}

        async def _failing_open_operation(*args, **kwargs):
            open_op_calls["n"] += 1
            held = rows("SELECT COUNT(*) FROM level_op_locks WHERE guild_id=? AND user_id=?",
                        (GUILD, USER))[0][0]
            if held != 1:
                raise AssertionError(f"Expected active lease in level_op_locks, found {held}")
            raise RuntimeError("simulated DB failure inside ops.open_operation")

        level_ops.open_operation = _failing_open_operation
        try:
            with self.assertRaises(RuntimeError):
                await reset_member(
                    GUILD, USER, apply=True,
                    reversed_by=999, reason="reset_member open_operation failure",
                    allow_production=True,
                    member=person)
            self.assertEqual(
                rows("SELECT COUNT(*) FROM level_op_locks WHERE guild_id=? AND user_id=?",
                     (GUILD, USER)),
                [(0,)],
                "per-member lease in level_op_locks must be released when ops.open_operation raises in reset_member")

            with self.assertRaises(RuntimeError):
                await rollback_xp_operation(
                    GUILD, USER, operation_id=op_mut, apply=True,
                    reversed_by=999, reason="rollback_xp_operation open_operation failure",
                    member=person)
            self.assertEqual(
                rows("SELECT COUNT(*) FROM level_op_locks WHERE guild_id=? AND user_id=?",
                     (GUILD, USER)),
                [(0,)],
                "per-member lease in level_op_locks must be released when ops.open_operation raises in rollback_xp_operation")
        finally:
            level_ops.open_operation = real_open_op

        self.assertEqual(open_op_calls["n"], 2)
        self.assertIn(r_shared, person.roles)

        # 2c. Exercise `reset_member(..., apply=True)` while the competing `timed_holdings`
        # grant is active: XP/level resets to 0, but Discord role 980 is preserved on member!
        reset_keep = await reset_member(
            GUILD, USER, apply=True,
            reversed_by=999, reason="reset_member keeps role due to timed_holdings",
            allow_production=True,
            member=person)
        self.assertTrue(reset_keep["applied"])
        person.remove_roles.assert_not_awaited()
        self.assertIn(r_shared, person.roles,
                      "reset_member must preserve Discord role 980 while timed_holdings row is active")
        self.assertEqual(
            rows("SELECT COUNT(*) FROM level_op_locks WHERE guild_id=? AND user_id=?",
                 (GUILD, USER)),
            [(0,)])

        # 3. Re-seed level 10 claim, delete the timed holding, and run `rollback_xp_operation` -> removes role!
        execute("INSERT OR REPLACE INTO levels (guild_id, user_id, xp, level) VALUES (?, ?, 5000, 10)",
                (GUILD, USER))
        op_mut2 = "xp_set-test-p3-b"
        await level_ops.record_xp_mutation(
            guild_id=GUILD, user_id=USER, source="setxp", actor_id=999,
            reason="grant level 10 again", xp_before=0, xp_after=5000,
            level_before=0, level_after=10, crossings=[10], operation_id=op_mut2)
        execute("""
            INSERT INTO level_reward_claims
                (guild_id, user_id, reward_level, track, reward_ref, payload_json,
                 status, created_at, fulfilled_at, source, operation_id)
            VALUES (?, ?, 10, 'role', '980', ?, 'fulfilled',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00',
                    'setxp', ?)
        """, (GUILD, USER, json.dumps({"role_id": 980}), op_mut2))

        await TO.delete_timed_holding(th["entry_key"])
        rb_ok = await rollback_xp_operation(
            GUILD, USER, operation_id=op_mut2, apply=True,
            reversed_by=999, reason="retry after entitlement error cleared",
            member=person)
        self.assertTrue(rb_ok["applied"])
        person.remove_roles.assert_awaited_once()
        self.assertNotIn(r_shared, person.roles)
        self.assertEqual(
            rows("SELECT COUNT(*) FROM level_op_locks WHERE guild_id=? AND user_id=?",
                 (GUILD, USER)),
            [(0,)])
        self.assertEqual(
            rows("SELECT rolled_back FROM xp_mutations WHERE operation_id=?", (op_mut2,)),
            [(1,)])

    async def test_audit_fix_1_permanent_color_and_2_legacy_xp_boost_late_refund(self):
        """Audit Fixes 1 & 2 regression:
        1. Permanent Color listing (`type='color', duration_hours=None`, where
           `itype='color'` and `internal_type='role'`) rolls back its
           `inventory_items` row, `equipped_roles` slot, and Discord role when
           late-refunded.
        2. Legacy `xp_boost` listing (`type='xp_boost'`) deletes the delivered
           `leveling_active_boosts` row when late-refunded while preserving any
           unrelated active boosts.
        """
        import cogs.shop as shop_mod

        r_color = role_stub(711, "PermanentEmerald")
        roles_map = {711: r_color}
        start_bal = rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                         (GUILD, USER))[0][0]

        real_deliver = shop_mod._deliver_purchase

        async def _deliver_then_refund(*args, **kwargs):
            op_id = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            # Model an in-flight worker from the pre-delivering protocol: it wrote
            # neither a delivery intent nor the provenance marker. Late-delivery
            # recovery remains required for such legacy operations.
            execute("UPDATE shop_purchase_operations SET status='pending', "
                    "delivery_intent=NULL, provenance_tracked=0 WHERE op_id=?", (op_id,))
            await TO.claim_purchase_transition(
                op_id, from_statuses=(TO.PURCHASE_PENDING,),
                to_status=TO.PURCHASE_UNCERTAIN, detail="operator timeout")
            await TO.resolve_purchase_operation(
                op_id, action="refund", confirmed=True,
                note="operator refunded before late delivery finalized")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        shop_mod._deliver_purchase = _deliver_then_refund
        try:
            # 1. Permanent Color (duration_hours=None -> itype='color', internal_type='role')
            perm_color_id = shop_item(
                "color", price=300, name="PermanentEmerald",
                role_id=711, duration_hours=None, stock=3)
            itx, person, bot, server = purchase_ctx(granted_role=r_color)
            server.get_role = lambda rid: roles_map.get(int(rid))

            async def _add_r(r, reason=None):
                if r not in person.roles:
                    person.roles.append(r)

            async def _rem_r(r, reason=None):
                person.roles = [x for x in person.roles if x.id != r.id]

            person.add_roles = AsyncMock(side_effect=_add_r)
            person.remove_roles = AsyncMock(side_effect=_rem_r)

            await process_purchase(itx, perm_color_id)
            self.assertEqual(
                rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                     (GUILD, USER))[0][0],
                start_bal,
                "permanent Color buyer refunded")
            self.assertEqual(
                rows("SELECT COUNT(*) FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='PermanentEmerald' AND quantity > 0",
                     (GUILD, USER)),
                [(0,)],
                "late permanent Color inventory row must be rolled back")
            self.assertIsNone(
                await get_equipped(GUILD, USER),
                "late permanent Color equip slot must be cleared")
            self.assertNotIn(
                r_color, person.roles,
                "late permanent Color Discord role must be removed when unentitled")

            # 2. Legacy xp_boost listing -> removes only its own boost row, keeps unrelated boost
            execute(
                "INSERT INTO leveling_active_boosts (guild_id, user_id, multiplier, expires_at, source) "
                "VALUES (?, ?, 1.5, ?, 'potion')",
                (GUILD, USER, iso_in(6)))
            existing_boost_ids = [
                r[0] for r in rows(
                    "SELECT id FROM leveling_active_boosts WHERE guild_id=? AND user_id=?",
                    (GUILD, USER))
            ]
            self.assertEqual(len(existing_boost_ids), 1)

            xp_boost_id = shop_item(
                "xp_boost", price=200, name="LegacyDoubleXP",
                duration_hours=4, multiplier=2.0, stock=3)
            itx_boost, _, _, _ = purchase_ctx()
            itx_boost.user = person
            itx_boost.guild = server
            itx_boost.client = bot

            await process_purchase(itx_boost, xp_boost_id)
            self.assertEqual(
                rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                     (GUILD, USER))[0][0],
                start_bal,
                "xp_boost buyer refunded")
            remaining_boosts = rows(
                "SELECT id, multiplier, source FROM leveling_active_boosts WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
            self.assertEqual(
                remaining_boosts,
                [(existing_boost_ids[0], 1.5, "potion")],
                "late xp_boost row removed while unrelated potion boost is preserved")
        finally:
            shop_mod._deliver_purchase = real_deliver

    async def test_audit_fix_3_safe_inventory_compensation_prior_and_concurrent_grants(self):
        """Audit Fix 3 regression:
        1. When `prior_inventory` exists for a permanent role/Color, late-refund
           compensation restores `prior_inventory` cleanly when no concurrent
           write occurred.
        2. When a concurrent independent role grant (`set_quantity`) or quantity
           change (`give_item`) modifies `inventory_items` before compensation
           runs, compensation does NOT delete the row or overwrite it with the
           stale `prior_inventory` snapshot.
        3. For stackable items (`potion`, `title`, `custom`), a concurrent
           independent `give_item` during late-refund compensation loses 0 units
           (only the 1 unit from the compensated purchase is deducted).
        """
        import cogs.shop as shop_mod
        from utils.inventory import give_item, set_quantity

        r_role = role_stub(712, "SolarCrown")
        roles_map = {712: r_role}

        # Case 1: `prior_inventory` exists (member already owned SolarCrown from level_claim)
        await set_quantity(
            GUILD, USER, "SolarCrown", 1,
            item_type="role", source="level_claim",
            metadata={"role_id": 712, "origin": "level_claim"})
        execute(
            "UPDATE inventory_items SET updated_at='2026-01-01 00:00:00' "
            "WHERE guild_id=? AND user_id=? AND item_name='SolarCrown'",
            (GUILD, USER))

        perm_role_id = shop_item(
            "role", price=250, name="SolarCrown",
            role_id=712, duration_hours=None, stock=5)
        itx1, person1, bot1, server1 = purchase_ctx(
            granted_role=r_role, roles_held=(r_role,))
        server1.get_role = lambda rid: roles_map.get(int(rid))

        real_deliver = shop_mod._deliver_purchase

        async def _deliver_then_refund(*args, **kwargs):
            op_id = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            # Model an in-flight worker from the pre-delivering protocol: it wrote
            # neither a delivery intent nor the provenance marker. Late-delivery
            # recovery remains required for such legacy operations.
            execute("UPDATE shop_purchase_operations SET status='pending', "
                    "delivery_intent=NULL, provenance_tracked=0 WHERE op_id=?", (op_id,))
            await TO.claim_purchase_transition(
                op_id, from_statuses=(TO.PURCHASE_PENDING,),
                to_status=TO.PURCHASE_UNCERTAIN, detail="timeout")
            await TO.resolve_purchase_operation(
                op_id, action="refund", confirmed=True, note="refunded")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        shop_mod._deliver_purchase = _deliver_then_refund
        try:
            await process_purchase(itx1, perm_role_id)
        finally:
            shop_mod._deliver_purchase = real_deliver

        self.assertEqual(
            rows("SELECT quantity, source, updated_at FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='SolarCrown'",
                 (GUILD, USER)),
            [(1, "level_claim", "2026-01-01 00:00:00")],
            "prior_inventory snapshot restored when no concurrent write occurred")
        self.assertIn(r_role, person1.roles)

        # Case 2: No prior row existed, late shop purchase writes SolarCrown, AND
        # a concurrent independent admin grant overwrites SolarCrown before compensation runs!
        execute("DELETE FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='SolarCrown'",
                (GUILD, USER))

        async def _deliver_then_concurrent_admin_grant_and_refund(*args, **kwargs):
            op_id = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            # Model an in-flight worker from the pre-delivering protocol: it wrote
            # neither a delivery intent nor the provenance marker. Late-delivery
            # recovery remains required for such legacy operations.
            execute("UPDATE shop_purchase_operations SET status='pending', "
                    "delivery_intent=NULL, provenance_tracked=0 WHERE op_id=?", (op_id,))
            await TO.claim_purchase_transition(
                op_id, from_statuses=(TO.PURCHASE_PENDING,),
                to_status=TO.PURCHASE_UNCERTAIN, detail="timeout")
            await TO.resolve_purchase_operation(
                op_id, action="refund", confirmed=True, note="refunded")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            # Independent admin grant arrives after the delayed Shop delivery.
            await set_quantity(
                GUILD, USER, "SolarCrown", 1,
                item_type="role", source="admin_grant",
                metadata={"role_id": 712, "granted_by": "admin"})
            execute(
                "UPDATE inventory_items SET source='admin_grant', updated_at='2026-06-01 12:00:00' "
                "WHERE guild_id=? AND user_id=? AND item_name='SolarCrown'",
                (GUILD, USER))
            return res

        itx2, person2, bot2, server2 = purchase_ctx(granted_role=r_role)
        server2.get_role = lambda rid: roles_map.get(int(rid))

        async def _add_r2(r, reason=None):
            if r not in person2.roles:
                person2.roles.append(r)

        async def _rem_r2(r, reason=None):
            person2.roles = [x for x in person2.roles if x.id != r.id]

        person2.add_roles = AsyncMock(side_effect=_add_r2)
        person2.remove_roles = AsyncMock(side_effect=_rem_r2)

        shop_mod._deliver_purchase = _deliver_then_concurrent_admin_grant_and_refund
        try:
            await process_purchase(itx2, perm_role_id)
        finally:
            shop_mod._deliver_purchase = real_deliver

        self.assertEqual(
            rows("SELECT quantity, source, updated_at FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='SolarCrown'",
                 (GUILD, USER)),
            [(1, "admin_grant", "2026-06-01 12:00:00")],
            "concurrent independent admin role grant must NOT be deleted by late shop rollback")
        self.assertIn(
            r_role, person2.roles,
            "Discord role must be retained because concurrent independent admin grant entitles it")

        # Case 3: Stackable item with concurrent independent `give_item(+2)` during late-refund compensation
        title_id = shop_item("title", price=100, name="StarVoyager", stock=5)

        async def _deliver_item_then_concurrent_grant_and_refund(*args, **kwargs):
            op_id = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            # Model an in-flight worker from the pre-delivering protocol: it wrote
            # neither a delivery intent nor the provenance marker. Late-delivery
            # recovery remains required for such legacy operations.
            execute("UPDATE shop_purchase_operations SET status='pending', "
                    "delivery_intent=NULL, provenance_tracked=0 WHERE op_id=?", (op_id,))
            await TO.claim_purchase_transition(
                op_id, from_statuses=(TO.PURCHASE_PENDING,),
                to_status=TO.PURCHASE_UNCERTAIN, detail="timeout")
            await TO.resolve_purchase_operation(
                op_id, action="refund", confirmed=True, note="refunded")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            # Quest grants two independent units after the Shop unit.
            await give_item(GUILD, USER, "StarVoyager", 2, item_type="title", source="quest")
            return res

        itx3, _, _, _ = purchase_ctx()
        itx3.user = person2
        itx3.guild = server2
        itx3.client = bot2

        shop_mod._deliver_purchase = _deliver_item_then_concurrent_grant_and_refund
        try:
            await process_purchase(itx3, title_id)
        finally:
            shop_mod._deliver_purchase = real_deliver

        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='StarVoyager'",
                 (GUILD, USER)),
            [(2,)],
            "only the 1 unit from the compensated shop purchase is removed; the 2 concurrent quest units remain")

    async def test_audit_fix_4_preexisting_role_and_independent_entitlements_protected(self):
        """Audit Fix 4 + (h) regression:
        1. If the member ALREADY held the Discord role before the purchase (e.g.
           an admin/reaction role not recorded in any bot DB table), late-refund
           compensation for both timed Color/role and permanent Color/role never
           calls `remove_roles` and leaves no retry row to strip it later.
        2. Even when the purchase DID add the role (or when `role_still_entitled`
           is evaluated), independent Level (`level_reward_claims`), Prestige
           (`prestige_config` + `levels.prestige`), and Booster (`booster_roles` +
           `premium_since`) entitlements protect the Discord role from removal.
        """
        import cogs.shop as shop_mod

        r_pre = role_stub(713, "AdminGrantedRole")
        r_lvl = role_stub(714, "LevelEntitledRole")
        r_pres = role_stub(715, "PrestigeEntitledRole")
        r_boost = role_stub(716, "BoosterEntitledRole")
        roles_map = {
            713: r_pre,
            714: r_lvl,
            715: r_pres,
            716: r_boost,
        }

        real_deliver = shop_mod._deliver_purchase

        async def _deliver_then_refund(*args, **kwargs):
            op_id = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            # Model an in-flight worker from the pre-delivering protocol: it wrote
            # neither a delivery intent nor the provenance marker. Late-delivery
            # recovery remains required for such legacy operations.
            execute("UPDATE shop_purchase_operations SET status='pending', "
                    "delivery_intent=NULL, provenance_tracked=0 WHERE op_id=?", (op_id,))
            await TO.claim_purchase_transition(
                op_id, from_statuses=(TO.PURCHASE_PENDING,),
                to_status=TO.PURCHASE_UNCERTAIN, detail="timeout")
            await TO.resolve_purchase_operation(
                op_id, action="refund", confirmed=True, note="refunded")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        shop_mod._deliver_purchase = _deliver_then_refund
        try:
            # 1a. Timed Color where member ALREADY held r_pre on Discord (no DB entitlement)
            timed_pre_id = shop_item(
                "color", price=100, name="TimedPreHeld",
                role_id=713, duration_hours=12, stock=5)
            itx, person, bot, server = purchase_ctx(
                granted_role=r_pre, roles_held=(r_pre,))
            server.get_role = lambda rid: roles_map.get(int(rid))
            person.remove_roles = AsyncMock()

            await process_purchase(itx, timed_pre_id)
            person.remove_roles.assert_not_awaited()
            self.assertIn(r_pre, person.roles,
                          "pre-existing Discord role must never be removed by timed Color rollback")
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=713",
                     (GUILD, USER)),
                [(0,)],
                "no expired timed_holdings retry row left behind to strip pre-existing role later")

            # 1b. Permanent Color where member ALREADY held r_pre on Discord (no DB entitlement)
            perm_pre_id = shop_item(
                "color", price=100, name="PermPreHeld",
                role_id=713, duration_hours=None, stock=5)
            await process_purchase(itx, perm_pre_id)
            person.remove_roles.assert_not_awaited()
            self.assertIn(r_pre, person.roles,
                          "pre-existing Discord role must never be removed by permanent Color rollback")
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=713",
                     (GUILD, USER)),
                [(0,)])

            # 2. Purchase adds the role (`role_added=True`), and before rollback runs the member
            # has an independent Level claim (714), Prestige (715), or Booster (716) entitlement!
            from utils import level_claims
            await level_claims.ensure_tables()
            execute("""
                INSERT INTO level_reward_claims
                    (guild_id, user_id, reward_level, track, reward_ref, payload_json,
                     status, created_at, fulfilled_at, source, operation_id)
                VALUES (?, ?, 15, 'role', '714', ?, 'fulfilled',
                        '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00',
                        'level', 'op-lvl-714')
            """, (GUILD, USER, json.dumps({"role_id": 714})))

            # Member is at Prestige tier 3 (from seed_member)
            execute("INSERT OR REPLACE INTO prestige_roles (guild_id, tier, role_id) VALUES (?, 3, 715)",
                    (GUILD,))
            execute("""
                INSERT OR REPLACE INTO boost_config
                    (guild_id, enabled, boost1_role_id, boost2_role_id)
                VALUES (?, 1, 716, NULL)
            """, (GUILD,))

            for rid, r_obj, label in (
                (714, r_lvl, "LevelClaimColor"),
                (715, r_pres, "PrestigeColor"),
                (716, r_boost, "BoosterColor"),
            ):
                cid = shop_item(
                    "color", price=100, name=label,
                    role_id=rid, duration_hours=None, stock=5)
                itx_e, person_e, bot_e, server_e = purchase_ctx(granted_role=r_obj)
                server_e.get_role = lambda x: roles_map.get(int(x))
                if rid == 716:
                    person_e.premium_since = datetime.now(timezone.utc)
                    person_e.premium_subscription_count = 1
                else:
                    person_e.premium_since = None
                    person_e.premium_subscription_count = 0

                async def _add_re(r, reason=None, _p=person_e):
                    if r not in _p.roles:
                        _p.roles.append(r)

                person_e.add_roles = AsyncMock(side_effect=_add_re)
                person_e.remove_roles = AsyncMock()

                await process_purchase(itx_e, cid)
                person_e.remove_roles.assert_not_awaited()
                self.assertIn(
                    r_obj, person_e.roles,
                    f"independent entitlement for {label} (role {rid}) must protect Discord role")
        finally:
            shop_mod._deliver_purchase = real_deliver

    async def test_audit_fix_5_retryable_role_removal_failures_for_timed_and_permanent_roles(self):
        """Audit Fix 5 regression:
        When `remove_roles` raises a Discord error during late-refund compensation
        for EITHER a timed holding (`h:<id>`) OR a permanent role/Color (`i:<id>`):
          1. No active grant is visible in `get_inventory()` or `get_timed_holdings()`.
          2. A durable expired retry marker remains in `timed_holdings` so the
             failure is not forgotten.
          3. Running `cleanup_expired_holdings(bot)` retries `remove_roles`,
             removes the Discord role once Discord recovers, and deletes the
             retry marker.
          4. If the member acquires an independent entitlement before the retry
             runs, `cleanup_expired_holdings(bot)` preserves the Discord role
             and deletes the retry marker without calling `remove_roles`.
        """
        import cogs.shop as shop_mod

        r_timed = role_stub(717, "RetryTimedRole")
        r_perm = role_stub(718, "RetryPermColor")
        r_ent = role_stub(719, "RetryLaterEntitled")
        roles_map = {717: r_timed, 718: r_perm, 719: r_ent}

        real_deliver = shop_mod._deliver_purchase

        async def _deliver_then_refund(*args, **kwargs):
            op_id = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            # Model an in-flight worker from the pre-delivering protocol: it wrote
            # neither a delivery intent nor the provenance marker. Late-delivery
            # recovery remains required for such legacy operations.
            execute("UPDATE shop_purchase_operations SET status='pending', "
                    "delivery_intent=NULL, provenance_tracked=0 WHERE op_id=?", (op_id,))
            await TO.claim_purchase_transition(
                op_id, from_statuses=(TO.PURCHASE_PENDING,),
                to_status=TO.PURCHASE_UNCERTAIN, detail="timeout")
            await TO.resolve_purchase_operation(
                op_id, action="refund", confirmed=True, note="refunded")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        shop_mod._deliver_purchase = _deliver_then_refund
        try:
            for kind, dur, rid, r_obj, name in (
                ("color", 24, 717, r_timed, "RetryTimedRole"),
                ("color", None, 718, r_perm, "RetryPermColor"),
            ):
                item_id = shop_item(
                    kind, price=100, name=name,
                    role_id=rid, duration_hours=dur, stock=5)
                itx, person, bot, server = purchase_ctx(granted_role=r_obj)
                server.get_role = lambda x: roles_map.get(int(x))

                async def _add_r(r, reason=None, _p=person):
                    if r not in _p.roles:
                        _p.roles.append(r)

                person.add_roles = AsyncMock(side_effect=_add_r)
                person.remove_roles = AsyncMock(
                    side_effect=RuntimeError("Discord 503 during late role removal"))

                await process_purchase(itx, item_id)

                # 1. No active grant visible in inventory or active timed_holdings
                active_inv = await get_inventory(GUILD, USER, include_empty=False)
                self.assertEqual(
                    [e for e in active_inv if e["item_name"] == name],
                    [],
                    f"{name}: no active inventory grant may remain when remove_roles fails")
                self.assertEqual(
                    [h for h in await TO.get_timed_holdings(GUILD, USER) if h["role_id"] == rid],
                    [],
                    f"{name}: no active timed holding may remain when remove_roles fails")

                # 2. Durable expired retry marker exists in timed_holdings while role is still on member
                self.assertIn(r_obj, person.roles)
                self.assertEqual(
                    rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=?",
                         (GUILD, USER, rid)),
                    [(1,)],
                    f"{name}: expired retry marker must be preserved when remove_roles fails")

                # 3. Retry via `cleanup_expired_holdings(bot)` after Discord recovers
                async def _rem_ok(r, reason=None, _p=person):
                    _p.roles = [x for x in _p.roles if x.id != r.id]

                person.remove_roles = AsyncMock(side_effect=_rem_ok)
                sweep = await TO.cleanup_expired_holdings(bot)
                self.assertEqual(sweep["removed"], 1)
                self.assertNotIn(
                    r_obj, person.roles,
                    f"{name}: retry cleanup must remove the Discord role once Discord recovers")
                self.assertEqual(
                    rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=?",
                         (GUILD, USER, rid)),
                    [(0,)],
                    f"{name}: retry marker deleted after successful role removal")

            # 4. If `remove_roles` fails during late rollback, and then the member earns an
            # independent entitlement before retry runs, retry keeps the role and deletes the marker!
            ent_id = shop_item(
                "color", price=100, name="RetryLaterEntitled",
                role_id=719, duration_hours=None, stock=5)
            itx_e, person_e, bot_e, server_e = purchase_ctx(granted_role=r_ent)
            server_e.get_role = lambda x: roles_map.get(int(x))

            async def _add_re(r, reason=None):
                if r not in person_e.roles:
                    person_e.roles.append(r)

            person_e.add_roles = AsyncMock(side_effect=_add_re)
            person_e.remove_roles = AsyncMock(
                side_effect=RuntimeError("Discord 503 during late role removal"))

            await process_purchase(itx_e, ent_id)
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=719",
                     (GUILD, USER)),
                [(1,)])

            # Grant an independent fulfilled level claim for role 719 before retry runs
            from utils import level_claims
            await level_claims.ensure_tables()
            execute("""
                INSERT INTO level_reward_claims
                    (guild_id, user_id, reward_level, track, reward_ref, payload_json,
                     status, created_at, fulfilled_at, source, operation_id)
                VALUES (?, ?, 20, 'role', '719', ?, 'fulfilled',
                        '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00',
                        'level', 'op-lvl-719')
            """, (GUILD, USER, json.dumps({"role_id": 719})))

            person_e.remove_roles = AsyncMock()
            sweep2 = await TO.cleanup_expired_holdings(bot_e)
            self.assertEqual(sweep2["removed"], 1)
            person_e.remove_roles.assert_not_awaited()
            self.assertIn(
                r_ent, person_e.roles,
                "retry must preserve Discord role when member gained an independent entitlement")
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=719",
                     (GUILD, USER)),
                [(0,)])
        finally:
            shop_mod._deliver_purchase = real_deliver

    async def test_fix_f1_late_discord_role_removal_stale_interaction_user_vs_cached_guild_member(self):
        """Fix F1 regression:
        When `interaction.user` is an interaction-start snapshot (separate `Member`
        object whose `.roles` list is never mutated by `grant_timed_product` or
        `give_reward`/`equip_role`), late-refund compensation in `process_purchase`
        must:
          1. Never use `interaction.user.roles` as the deciding snapshot for role removal.
          2. Resolve the current cached guild `Member` (`guild.get_member(user_id)`) and
             remove the Discord role from it on both `h:` (timed) and permanent-role paths.
          3. Retain the durable retry marker in `timed_holdings` when role removal fails,
             until a subsequent retry succeeds or establishes an independent entitlement.
          4. Never remove a role protected by an independent entitlement (e.g. Prestige,
             Level, Booster, another Color, or another inventory grant).
        """
        import cogs.shop as shop_mod
        from cogs.shop import process_purchase
        from utils.inventory import get_inventory_entries as get_inventory

        r_timed = role_stub(721, "StaleItxTimedColor")
        r_perm = role_stub(722, "StaleItxPermColor")
        r_fail = role_stub(723, "StaleItxRetryColor")
        r_prot = role_stub(724, "StaleItxProtectedColor")
        roles_map = {721: r_timed, 722: r_perm, 723: r_fail, 724: r_prot}

        timed_id = shop_item(
            "color", price=100, name="StaleItxTimed",
            role_id=721, duration_hours=24, stock=5)
        perm_id = shop_item(
            "color", price=100, name="StaleItxPerm",
            role_id=722, duration_hours=None, stock=5)
        fail_id = shop_item(
            "color", price=100, name="StaleItxRetry",
            role_id=723, duration_hours=None, stock=5)
        prot_id = shop_item(
            "color", price=100, name="StaleItxProtected",
            role_id=724, duration_hours=None, stock=5)

        real_deliver = shop_mod._deliver_purchase

        async def _deliver_then_refund(*args, **kwargs):
            last_op = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            execute(
                "UPDATE shop_purchase_operations SET status=? WHERE op_id=?",
                (TO.PURCHASE_UNCERTAIN, last_op))
            await TO.resolve_purchase_operation(
                last_op, action="refund", confirmed=True,
                note="late refund with separate interaction.user vs guild.get_member")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        def _make_split_member_ctx(granted_role):
            # `cached_member` is returned by `guild.get_member(USER)` and mutated by delivery.
            # `stale_itx_user` is a separate `SimpleNamespace` on `interaction.user` whose
            # `.roles` remains empty (`[]`) throughout delivery!
            itx, cached_member, bot, guild = purchase_ctx(granted_role=granted_role)
            guild.get_role = lambda rid: roles_map.get(int(rid))

            async def _add_to_cached(r, reason=None):
                if r not in cached_member.roles:
                    cached_member.roles.append(r)

            async def _rem_from_cached(r, reason=None):
                cached_member.roles = [x for x in cached_member.roles if x.id != r.id]

            cached_member.add_roles = AsyncMock(side_effect=_add_to_cached)
            cached_member.remove_roles = AsyncMock(side_effect=_rem_from_cached)

            stale_itx_user = member()
            stale_itx_user.roles = []
            stale_itx_user.add_roles = AsyncMock()
            stale_itx_user.remove_roles = AsyncMock()
            itx.user = stale_itx_user
            return itx, stale_itx_user, cached_member, bot, guild

        shop_mod._deliver_purchase = _deliver_then_refund
        try:
            # 1. Timed `h:` path: `interaction.user.roles` is `[]`, `cached_member.roles` has `r_timed`
            itx_t, stale_t, cached_t, _, _ = _make_split_member_ctx(r_timed)
            await process_purchase(itx_t, timed_id)
            self.assertEqual(stale_t.roles, [])
            cached_t.remove_roles.assert_awaited_once()
            self.assertNotIn(
                r_timed, cached_t.roles,
                "Timed h: late rollback must remove role from cached guild member even when interaction.user is stale")
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=721",
                     (GUILD, USER)),
                [(0,)])

            # 2. Permanent role path: `interaction.user.roles` is `[]`, `cached_member.roles` has `r_perm`
            itx_p, stale_p, cached_p, _, _ = _make_split_member_ctx(r_perm)
            await process_purchase(itx_p, perm_id)
            self.assertEqual(stale_p.roles, [])
            cached_p.remove_roles.assert_awaited_once()
            self.assertNotIn(
                r_perm, cached_p.roles,
                "Permanent role late rollback must remove role from cached guild member even when interaction.user is stale")
            self.assertEqual(
                [e for e in await get_inventory(GUILD, USER, include_empty=False) if e["item_name"] == "StaleItxPerm"],
                [])
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=722",
                     (GUILD, USER)),
                [(0,)])

            # 3. Retry marker retention when `cached_member.remove_roles` fails
            itx_f, stale_f, cached_f, bot_f, _ = _make_split_member_ctx(r_fail)
            cached_f.remove_roles = AsyncMock(side_effect=RuntimeError("Discord 503"))
            await process_purchase(itx_f, fail_id)
            self.assertIn(r_fail, cached_f.roles)
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=723",
                     (GUILD, USER)),
                [(1,)],
                "Retry marker must remain in timed_holdings when remove_roles on cached member fails")

            async def _rem_f_ok(r, reason=None):
                cached_f.roles = [x for x in cached_f.roles if x.id != r.id]

            cached_f.remove_roles = AsyncMock(side_effect=_rem_f_ok)
            sweep = await TO.cleanup_expired_holdings(bot_f)
            self.assertEqual(sweep["removed"], 1)
            self.assertNotIn(r_fail, cached_f.roles)
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=723",
                     (GUILD, USER)),
                [(0,)])

            # 4. Independent entitlement (Prestige tier 3 role 724) protects the role on `cached_member`
            execute("INSERT OR REPLACE INTO prestige_roles (guild_id, tier, role_id) VALUES (?, ?, ?)",
                    (GUILD, 3, 724))
            itx_pr, _, cached_pr, _, _ = _make_split_member_ctx(r_prot)
            await process_purchase(itx_pr, prot_id)
            cached_pr.remove_roles.assert_not_awaited()
            self.assertIn(
                r_prot, cached_pr.roles,
                "Role protected by Prestige entitlement must not be removed during late rollback")
        finally:
            shop_mod._deliver_purchase = real_deliver

    async def test_fix_f2_failed_inventory_compensation_not_abandoned_and_durably_recovered(self):
        """Fix F2 regression:
        1. `rollback_role_inventory_grant` handles both `BEGIN IMMEDIATE` raising
           `OperationalError` and a statement after `BEGIN IMMEDIATE` raising
           `OperationalError`, rolling back any active transaction and returning `False`.
        2. When `process_purchase` receives a failed `rollback_role_inventory_grant`
           (`False`), it does NOT continue as though compensation succeeded (does not
           run `role_still_entitled` against the un-rolled-back inventory row, does not
           report successful compensation, and keeps a durable `delivery_rollback`
           record on `shop_purchase_operations`).
        3. Once the database recovers, `reconcile_purchases` finishes the inventory
           compensation first and then runs `role_still_entitled` + `remove_roles`
           safely, while preserving any independent inventory grants or separate
           role entitlements acquired before recovery.
        """
        import sqlite3
        import aiosqlite
        import cogs.shop as shop_mod
        import utils.reward_engine as re_mod
        from cogs.shop import process_purchase
        from utils.inventory import get_inventory_entries as get_inventory, give_item, set_quantity

        # Part A: Direct unit tests of `rollback_role_inventory_grant` transaction errors
        await set_quantity(GUILD, USER, "TxFailureRole", 1, item_type="role",
                           metadata={"role_id": 730}, source="shop")
        delivered_snap = rows(
            "SELECT id, quantity, item_type, source, metadata, created_at, updated_at "
            "FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='TxFailureRole'",
            (GUILD, USER))[0]

        real_connect = re_mod.aiosqlite.connect

        class _BeginFailConn:
            def __init__(self, inner_ctx):
                self._inner_ctx = inner_ctx
                self._db = None

            async def __aenter__(self):
                self._db = await self._inner_ctx.__aenter__()
                real_exec = self._db.execute

                async def _exec(sql, *a, **kw):
                    if str(sql).strip().upper().startswith("BEGIN"):
                        raise sqlite3.OperationalError("database is locked on BEGIN IMMEDIATE")
                    return await real_exec(sql, *a, **kw)

                self._db.execute = _exec
                return self._db

            async def __aexit__(self, *exc):
                return await self._inner_ctx.__aexit__(*exc)

        re_mod.aiosqlite.connect = lambda *a, **kw: _BeginFailConn(real_connect(*a, **kw))
        try:
            ok_begin = await re_mod.rollback_role_inventory_grant(
                GUILD, USER, "TxFailureRole",
                prior_inv=None, delivered_inv=delivered_snap)
        finally:
            re_mod.aiosqlite.connect = real_connect
        self.assertFalse(
            ok_begin,
            "BEGIN IMMEDIATE raising OperationalError must be caught and return False")
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='TxFailureRole'",
                 (GUILD, USER)),
            [(1,)])

        class _MidTxFailConn:
            def __init__(self, inner_ctx):
                self._inner_ctx = inner_ctx
                self._db = None

            async def __aenter__(self):
                self._db = await self._inner_ctx.__aenter__()
                real_exec = self._db.execute

                async def _exec(sql, *a, **kw):
                    s = str(sql).strip().upper()
                    if s.startswith("DELETE FROM INVENTORY_ITEMS"):
                        raise sqlite3.OperationalError("simulated failure after transaction begins")
                    return await real_exec(sql, *a, **kw)

                self._db.execute = _exec
                return self._db

            async def __aexit__(self, *exc):
                return await self._inner_ctx.__aexit__(*exc)

        re_mod.aiosqlite.connect = lambda *a, **kw: _MidTxFailConn(real_connect(*a, **kw))
        try:
            ok_mid = await re_mod.rollback_role_inventory_grant(
                GUILD, USER, "TxFailureRole",
                prior_inv=None, delivered_inv=delivered_snap)
        finally:
            re_mod.aiosqlite.connect = real_connect
        self.assertFalse(
            ok_mid,
            "Failure after BEGIN IMMEDIATE must roll back and return False")
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='TxFailureRole'",
                 (GUILD, USER)),
            [(1,)])

        # Cleanup TxFailureRole
        self.assertTrue(await re_mod.rollback_role_inventory_grant(
            GUILD, USER, "TxFailureRole",
            prior_inv=None, delivered_inv=delivered_snap))

        # Part B: End-to-end `process_purchase` caller + durable recovery when DB fails during rollback
        r_f2 = role_stub(731, "DurableRecovColor")
        r_f2_ind = role_stub(732, "DurablePreserveColor")
        roles_map = {731: r_f2, 732: r_f2_ind}

        item_f2 = shop_item(
            "color", price=100, name="DurableRecovColor",
            role_id=731, duration_hours=None, stock=5)
        item_f2_ind = shop_item(
            "color", price=100, name="DurablePreserveColor",
            role_id=732, duration_hours=None, stock=5)

        real_deliver = shop_mod._deliver_purchase

        async def _deliver_then_refund(*args, **kwargs):
            last_op = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            execute(
                "UPDATE shop_purchase_operations SET status=? WHERE op_id=?",
                (TO.PURCHASE_UNCERTAIN, last_op))
            await TO.resolve_purchase_operation(
                last_op, action="refund", confirmed=True,
                note="refund before finalize")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        real_rollback_role = re_mod.rollback_role_inventory_grant

        async def _rollback_with_begin_fail(*a, **kw):
            re_mod.aiosqlite.connect = lambda *ca, **ckw: _BeginFailConn(real_connect(*ca, **ckw))
            try:
                return await real_rollback_role(*a, **kw)
            finally:
                re_mod.aiosqlite.connect = real_connect

        shop_mod._deliver_purchase = _deliver_then_refund
        try:
            itx1, person1, bot1, guild1 = purchase_ctx(granted_role=r_f2)
            guild1.get_role = lambda rid: roles_map.get(int(rid))

            async def _add1(r, reason=None):
                if r not in person1.roles:
                    person1.roles.append(r)

            async def _rem1(r, reason=None):
                person1.roles = [x for x in person1.roles if x.id != r.id]

            person1.add_roles = AsyncMock(side_effect=_add1)
            person1.remove_roles = AsyncMock(side_effect=_rem1)

            # Inject `BEGIN IMMEDIATE` OperationalError inside `rollback_role_inventory_grant`
            re_mod.rollback_role_inventory_grant = _rollback_with_begin_fail
            try:
                await process_purchase(itx1, item_f2)
            finally:
                re_mod.rollback_role_inventory_grant = real_rollback_role

            op_f2 = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            op_rec = await TO.get_purchase(op_f2)
            self.assertEqual(op_rec["status"], TO.PURCHASE_REFUNDED)
            self.assertTrue(
                bool(op_rec.get("delivery_rollback")),
                "Failed inventory rollback must leave a durable delivery_rollback record on shop_purchase_operations")

            # Caller must not have continued to remove_roles while inventory rollback failed,
            # and must surface pending rollback reconciliation in the response embed
            person1.remove_roles.assert_not_awaited()
            self.assertIn(r_f2, person1.roles)
            sent_embed = itx1.response.send_message.await_args.kwargs["embed"]
            self.assertTrue(
                any("Rollback pending reconciliation" in (f.name or "") for f in sent_embed.fields),
                "Response embed must explicitly report incomplete rollback pending reconciliation")

            # Now the database is healthy again: `reconcile_purchases` finishes inventory
            # compensation first and then removes the unentitled Discord role!
            rec_stats = await TO.reconcile_purchases(bot=bot1)
            self.assertGreaterEqual(rec_stats["completed"], 1, str(rec_stats))
            self.assertEqual(
                [e for e in await get_inventory(GUILD, USER, include_empty=False)
                 if e["item_name"] == "DurableRecovColor"],
                [],
                "Durable recovery must remove the late-delivered inventory item")
            person1.remove_roles.assert_awaited_once()
            self.assertNotIn(
                r_f2, person1.roles,
                "Durable recovery must remove the Discord role after inventory rollback succeeds")
            self.assertFalse(
                bool((await TO.get_purchase(op_f2)).get("delivery_rollback")),
                "delivery_rollback must be cleared after durable recovery completes")

            # Part C: Preservation of independent inventory grants and role entitlements during recovery
            itx2, person2, bot2, guild2 = purchase_ctx(granted_role=r_f2_ind)
            guild2.get_role = lambda rid: roles_map.get(int(rid))

            async def _add2(r, reason=None):
                if r not in person2.roles:
                    person2.roles.append(r)

            person2.add_roles = AsyncMock(side_effect=_add2)
            person2.remove_roles = AsyncMock()

            re_mod.rollback_role_inventory_grant = _rollback_with_begin_fail
            try:
                await process_purchase(itx2, item_f2_ind)
            finally:
                re_mod.rollback_role_inventory_grant = real_rollback_role

            op_f2_ind = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            self.assertTrue(bool((await TO.get_purchase(op_f2_ind)).get("delivery_rollback")))

            # Before recovery runs, an independent admin grant increments `DurablePreserveColor`
            # (so quantity becomes 2: 1 from the refunded shop delivery + 1 from the independent grant)
            await give_item(
                GUILD, USER, "DurablePreserveColor", 1,
                item_type="role", metadata={"role_id": 732}, source="admin_gift")

            rec_stats2 = await TO.reconcile_purchases(bot=bot2)
            self.assertGreaterEqual(rec_stats2["completed"], 1, str(rec_stats2))
            rem_inv = [
                e for e in await get_inventory(GUILD, USER, include_empty=False)
                if e["item_name"] == "DurablePreserveColor"
            ]
            self.assertEqual(len(rem_inv), 1)
            self.assertEqual(
                rem_inv[0]["quantity"], 1,
                "Recovery must deduct only the refunded purchase unit and preserve the independent grant")
            person2.remove_roles.assert_not_awaited()
            self.assertIn(
                r_f2_ind, person2.roles,
                "Recovery must preserve the Discord role when the independent inventory grant entitles it")
            self.assertFalse(bool((await TO.get_purchase(op_f2_ind)).get("delivery_rollback")))
        finally:
            shop_mod._deliver_purchase = real_deliver

    async def test_fix_f3_refunded_rebuy_preserves_existing_equipped_permanent_color(self):
        """Fix F3 regression:
        1. The member already owns and equips a permanent Color (`SolarCrown`, role_id=712).
        2. The member buys `SolarCrown` again via `process_purchase`.
        3. Delivery completes, but the second purchase is refunded before finalization.
        4. The prior inventory snapshot (`quantity=1`), the pre-existing `equipped_roles`
           entry (`entry_key = "i:<id>"`), and the Discord role on the member must all
           be preserved.
        """
        import cogs.shop as shop_mod
        from cogs.shop import process_purchase
        from utils.equip_engine import equip_role, get_equipped
        from utils.inventory import get_inventory_entries as get_inventory, set_quantity

        r_solar = role_stub(712, "SolarCrownRole")
        itx, person, bot, guild = purchase_ctx(granted_role=r_solar)
        guild.get_role = lambda rid: r_solar if int(rid) == 712 else None

        async def _add_r(r, reason=None):
            if r not in person.roles:
                person.roles.append(r)

        async def _rem_r(r, reason=None):
            person.roles = [x for x in person.roles if x.id != r.id]

        person.add_roles = AsyncMock(side_effect=_add_r)
        person.remove_roles = AsyncMock(side_effect=_rem_r)

        # 1. Pre-existing owned and equipped permanent Color
        await set_quantity(
            GUILD, USER, "SolarCrown", 1,
            item_type="role",
            metadata={"role_id": 712, "category": TO.CATEGORY_COLOR},
            source="shop")
        eq_res = await equip_role(bot, GUILD, USER, "SolarCrown")
        self.assertTrue(eq_res["success"], str(eq_res))
        prior_equipped = await get_equipped(GUILD, USER)
        self.assertIsNotNone(prior_equipped)
        self.assertEqual(prior_equipped["item_name"], "SolarCrown")
        self.assertEqual(prior_equipped["role_id"], 712)
        self.assertTrue(str(prior_equipped["entry_key"]).startswith("i:"))
        self.assertIn(r_solar, person.roles)

        rebuy_id = shop_item(
            "color", price=150, name="SolarCrown",
            role_id=712, duration_hours=None, stock=5)

        real_deliver = shop_mod._deliver_purchase

        async def _deliver_then_refund(*args, **kwargs):
            last_op = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            execute(
                "UPDATE shop_purchase_operations SET status=? WHERE op_id=?",
                (TO.PURCHASE_UNCERTAIN, last_op))
            await TO.resolve_purchase_operation(
                last_op, action="refund", confirmed=True,
                note="late refund of permanent Color re-buy")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        shop_mod._deliver_purchase = _deliver_then_refund
        try:
            # 2 & 3. Member re-buys `SolarCrown` and the re-buy is late-refunded
            await process_purchase(itx, rebuy_id)
        finally:
            shop_mod._deliver_purchase = real_deliver

        # 4. Prior inventory snapshot, pre-existing `equipped_roles` entry, and Discord role are preserved!
        inv_after = [
            e for e in await get_inventory(GUILD, USER, include_empty=False)
            if e["item_name"] == "SolarCrown"
        ]
        self.assertEqual(len(inv_after), 1)
        self.assertEqual(inv_after[0]["quantity"], 1)

        equipped_after = await get_equipped(GUILD, USER)
        self.assertIsNotNone(
            equipped_after,
            "Pre-existing equipped_roles entry must NOT be cleared when a re-buy of an owned permanent Color is refunded")
        self.assertEqual(equipped_after["entry_key"], prior_equipped["entry_key"])
        self.assertEqual(equipped_after["item_name"], "SolarCrown")
        self.assertEqual(equipped_after["role_id"], 712)

        person.remove_roles.assert_not_awaited()
        self.assertIn(r_solar, person.roles)

    async def test_fix_n1_departed_member_expiry_and_late_delivery_rollback(self):
        """Fix N1 regression:
        1. `guild.fetch_member` raising `discord.NotFound` during ordinary expiry
           retires the expired holding (`removed=1`) instead of keeping it forever,
           while preserving unrelated ownership and equip state.
        2. Other `fetch_member` exceptions (`discord.HTTPException(503)`,
           `discord.Forbidden`, `RuntimeError`) remain retryable (`kept=1`).
        3. In late-delivery compensation (`process_purchase` / `compensate_late_delivery`),
           when the member has left the guild (`fetch_member` raises `discord.NotFound`)
           on either timed (`h:`) or permanent-role (`internal_type == "role"`) paths,
           inventory/equip rollback still runs and the Discord-role portion is marked
           resolved without attempting `remove_roles` or leaving an endless retry marker.
        4. An older departed-member expired holding does not starve newer expired
           holdings within a small `cleanup_expired_holdings(bot, limit=1)` window.
        """
        import discord
        import cogs.shop as shop_mod
        from cogs.shop import process_purchase
        from utils.equip_engine import equip_role, get_equipped
        from utils.inventory import get_inventory_entries as get_inventory, set_quantity

        def _make_not_found():
            resp = SimpleNamespace(status=404, reason="Not Found")
            return discord.NotFound(resp, "10007: Unknown Member")

        def _make_http_503():
            resp = SimpleNamespace(status=503, reason="Service Unavailable")
            return discord.HTTPException(resp, "503 Service Unavailable")

        r_exp = role_stub(741, "DepartedExpiryRole")
        r_perm_keep = role_stub(742, "DepartedPermKeepRole")
        r_active = role_stub(743, "ActiveMemberRole")
        r_late_t = role_stub(744, "DepartedLateTimedRole")
        r_late_p = role_stub(745, "DepartedLatePermRole")
        roles_map = {
            741: r_exp,
            742: r_perm_keep,
            743: r_active,
            744: r_late_t,
            745: r_late_p,
        }

        # ── Part 1 & 2: Ordinary expiry (`NotFound` vs transient `HTTPException`) ──
        _, person, bot, guild = purchase_ctx(granted_role=r_exp)
        guild.get_role = lambda rid: roles_map.get(int(rid))
        granted = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="DepartedTimedColor", duration_hours=1,
            item_type="temp_role", category=TO.CATEGORY_COLOR, role_id=741)
        self.assertTrue(granted["success"])
        hid = int(granted["entry_key"].split(":", 1)[1])
        execute(
            "UPDATE timed_holdings SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (hid,))

        # Also give the member an unrelated permanent role item to verify unrelated ownership is untouched
        await set_quantity(
            GUILD, USER, "UnrelatedOwnedRole", 1,
            item_type="role", metadata={"role_id": 742}, source="shop")

        # Member is no longer in `guild.get_member` cache
        guild.get_member = lambda uid: None

        # 2a. Transient 503 from `fetch_member` must keep the holding for retry
        guild.fetch_member = AsyncMock(side_effect=_make_http_503())
        sweep_503 = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(sweep_503["removed"], 0, str(sweep_503))
        self.assertEqual(sweep_503["kept"], 1, str(sweep_503))
        self.assertEqual(
            rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?", (hid,)),
            [(1,)],
            "Transient fetch_member HTTPException must keep the expired holding for retry")

        # 1a. Confirmed `discord.NotFound` from `fetch_member` retires the expired holding
        guild.fetch_member = AsyncMock(side_effect=_make_not_found())
        sweep_404 = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(sweep_404["removed"], 1, str(sweep_404))
        self.assertEqual(sweep_404["kept"], 0, str(sweep_404))
        self.assertEqual(
            rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?", (hid,)),
            [(0,)],
            "Confirmed discord.NotFound must retire the expired holding")
        self.assertIsNone(await get_equipped(GUILD, USER))
        self.assertEqual(
            [e["item_name"] for e in await get_inventory(GUILD, USER, include_empty=False)],
            ["UnrelatedOwnedRole"],
            "Retiring departed member's expired holding must not clear unrelated ownership")

        # ── Part 4: Departed member row must not starve newer expired holdings under `limit=1` ──
        departed_uid = USER + 777
        active_uid = USER + 888
        active_member = member(active_uid)
        active_member.roles = [r_active]

        async def _rem_active(r, reason=None):
            active_member.roles = [x for x in active_member.roles if x.id != r.id]

        active_member.remove_roles = AsyncMock(side_effect=_rem_active)

        h_old_departed = await TO.grant_timed_holding(
            GUILD, departed_uid, "OldDepartedHolding",
            expires_at="1999-01-01T00:00:00+00:00",
            item_type="temp_role", role_id=741)
        h_new_active = await TO.grant_timed_holding(
            GUILD, active_uid, "NewerActiveHolding",
            expires_at="2001-01-01T00:00:00+00:00",
            item_type="temp_role", role_id=743)

        guild.get_member = lambda uid: active_member if int(uid) == active_uid else None

        async def _fetch_by_uid(uid):
            if int(uid) == departed_uid:
                raise _make_not_found()
            return active_member

        guild.fetch_member = AsyncMock(side_effect=_fetch_by_uid)

        # Tick 1 with `limit=1` retires the older departed-member holding
        tick1 = await TO.cleanup_expired_holdings(bot, limit=1)
        self.assertEqual(tick1["removed"], 1, str(tick1))
        self.assertEqual(
            rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?", (h_old_departed,)),
            [(0,)])
        # Tick 2 with `limit=1` now reaches and retires the newer active member's holding!
        tick2 = await TO.cleanup_expired_holdings(bot, limit=1)
        self.assertEqual(tick2["removed"], 1, str(tick2))
        self.assertEqual(
            rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?", (h_new_active,)),
            [(0,)])
        active_member.remove_roles.assert_awaited_once()
        self.assertNotIn(r_active, active_member.roles)

        # ── Part 3: Late-delivery rollback after member has left the guild ──
        execute("DELETE FROM inventory_items WHERE guild_id=? AND user_id=?", (GUILD, USER))
        timed_shop_id = shop_item(
            "color", price=100, name="DepartedLateTimed",
            role_id=744, duration_hours=24, stock=5)
        perm_shop_id = shop_item(
            "color", price=100, name="DepartedLatePerm",
            role_id=745, duration_hours=None, stock=5)

        real_deliver = shop_mod._deliver_purchase

        def _make_departed_after_delivery_ctx(granted_role):
            itx, live_m, bot_l, guild_l = purchase_ctx(granted_role=granted_role)
            guild_l.get_role = lambda rid: roles_map.get(int(rid))
            departed_flag = {"left": False}

            async def _add_r(r, reason=None):
                if r not in live_m.roles:
                    live_m.roles.append(r)

            live_m.add_roles = AsyncMock(side_effect=_add_r)
            live_m.remove_roles = AsyncMock()

            stale_itx_user = member()
            stale_itx_user.roles = [granted_role]
            stale_itx_user.remove_roles = AsyncMock(
                side_effect=AssertionError("must not call remove_roles on stale interaction.user after NotFound"))
            itx.user = stale_itx_user

            guild_l.get_member = lambda uid: (
                None if departed_flag["left"] else (live_m if int(uid) == USER else None)
            )

            async def _fetch_m(uid):
                if departed_flag["left"]:
                    raise _make_not_found()
                return live_m

            guild_l.fetch_member = AsyncMock(side_effect=_fetch_m)
            return itx, stale_itx_user, live_m, bot_l, guild_l, departed_flag

        itx_lt, stale_lt, live_lt, _, _, flag_lt = _make_departed_after_delivery_ctx(r_late_t)
        itx_lp, stale_lp, live_lp, _, _, flag_lp = _make_departed_after_delivery_ctx(r_late_p)
        active_flag = {"ref": flag_lt}

        async def _deliver_then_depart_and_refund(*args, **kwargs):
            last_op = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            execute(
                "UPDATE shop_purchase_operations SET status=? WHERE op_id=?",
                (TO.PURCHASE_UNCERTAIN, last_op))
            await TO.resolve_purchase_operation(
                last_op, action="refund", confirmed=True,
                note="refunded after member left guild")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            active_flag["ref"]["left"] = True
            return res

        shop_mod._deliver_purchase = _deliver_then_depart_and_refund
        try:
            # 3a. Timed `h:` late-delivery rollback when member has departed
            active_flag["ref"] = flag_lt
            await process_purchase(itx_lt, timed_shop_id)
            live_lt.remove_roles.assert_not_awaited()
            stale_lt.remove_roles.assert_not_awaited()
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=?",
                     (GUILD, USER)),
                [(0,)],
                "Timed h: late rollback for departed member must retire the holding without endless retry")
            op_lt = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            self.assertFalse(bool((await TO.get_purchase(op_lt)).get("delivery_rollback")))

            # 3b. Permanent role late-delivery rollback when member has departed:
            # inventory rollback and equip reconciliation complete, and no retry marker is left!
            active_flag["ref"] = flag_lp
            await process_purchase(itx_lp, perm_shop_id)
            live_lp.remove_roles.assert_not_awaited()
            stale_lp.remove_roles.assert_not_awaited()
            self.assertEqual(
                [e for e in await get_inventory(GUILD, USER, include_empty=False)
                 if e["item_name"] == "DepartedLatePerm"],
                [],
                "Departed member late rollback must still roll back the permanent role inventory grant")
            self.assertIsNone(await get_equipped(GUILD, USER))
            self.assertEqual(
                rows("SELECT COUNT(*) FROM timed_holdings WHERE guild_id=? AND user_id=?",
                     (GUILD, USER)),
                [(0,)],
                "Departed member permanent-role late rollback must not leave an endless retry marker")
            op_lp = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            self.assertFalse(bool((await TO.get_purchase(op_lp)).get("delivery_rollback")))
        finally:
            shop_mod._deliver_purchase = real_deliver

    async def test_fix_n2_descriptor_persistence_failure_vs_durable_restart_recovery(self):
        """Fix N2 regression:
        1. When saving the `delivery_rollback` descriptor fails AND inventory rollback
           also fails, `record_pending_delivery_rollback` returns `False`,
           `compensate_late_delivery` reports `durable_persisted=False`, and
           `process_purchase` reports `"Manual recovery required"` with the operation ID
           (never claiming `"Rollback pending reconciliation"` or promising automatic
           recovery after restart), without altering the purchase status to trigger a
           second refund.
        2. When descriptor persistence succeeds and inventory rollback fails, a
           simulated process restart (`_PENDING_DELIVERY_ROLLBACKS.clear()`) followed
           by `reconcile_purchases(bot=bot)` recovers from the durable SQLite
           descriptor and completes both inventory rollback and Discord role removal.
        """
        import sqlite3
        import cogs.shop as shop_mod
        import utils.reward_engine as re_mod
        from cogs.shop import process_purchase
        from utils.inventory import get_inventory_entries as get_inventory

        r_n2_fail = role_stub(751, "N2PersistFailColor")
        r_n2_ok = role_stub(752, "N2DurableRestartColor")
        roles_map = {751: r_n2_fail, 752: r_n2_ok}

        item_n2_fail = shop_item(
            "color", price=100, name="N2PersistFailColor",
            role_id=751, duration_hours=None, stock=5)
        item_n2_ok = shop_item(
            "color", price=100, name="N2DurableRestartColor",
            role_id=752, duration_hours=None, stock=5)

        real_deliver = shop_mod._deliver_purchase
        real_update_purchase = TO.update_purchase
        real_rollback_role = re_mod.rollback_role_inventory_grant

        async def _deliver_then_refund(*args, **kwargs):
            last_op = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            execute(
                "UPDATE shop_purchase_operations SET status=? WHERE op_id=?",
                (TO.PURCHASE_UNCERTAIN, last_op))
            await TO.resolve_purchase_operation(
                last_op, action="refund", confirmed=True,
                note="late refund for N2 test")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        async def _failing_update_delivery_rollback(op_id, **kwargs):
            if kwargs.get("delivery_rollback") is not None and kwargs.get("delivery_rollback") != "":
                raise sqlite3.OperationalError("simulated disk error writing delivery_rollback")
            return await real_update_purchase(op_id, **kwargs)

        async def _failing_inventory_rollback(*args, **kwargs):
            return False

        shop_mod._deliver_purchase = _deliver_then_refund
        try:
            # ── Case 1: Descriptor persistence fails AND inventory rollback fails ──
            itx1, person1, bot1, guild1 = purchase_ctx(granted_role=r_n2_fail)
            guild1.get_role = lambda rid: roles_map.get(int(rid))

            async def _add1(r, reason=None):
                if r not in person1.roles:
                    person1.roles.append(r)

            person1.add_roles = AsyncMock(side_effect=_add1)
            person1.remove_roles = AsyncMock()

            TO.update_purchase = _failing_update_delivery_rollback
            re_mod.rollback_role_inventory_grant = _failing_inventory_rollback
            try:
                await process_purchase(itx1, item_n2_fail)
            finally:
                TO.update_purchase = real_update_purchase
                re_mod.rollback_role_inventory_grant = real_rollback_role

            op_fail = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            op_row_fail = await TO.get_purchase(op_fail)
            self.assertEqual(op_row_fail["status"], TO.PURCHASE_REFUNDED)
            self.assertEqual(op_row_fail["refunded"], 1)
            self.assertIsNone(
                op_row_fail.get("delivery_rollback"),
                "DB delivery_rollback column is NULL because descriptor persistence failed")

            embed1 = itx1.response.send_message.await_args.kwargs["embed"]
            field_names1 = [f.name or "" for f in embed1.fields]
            field_values1 = "\n".join(f.value or "" for f in embed1.fields)
            self.assertIn(
                "Manual recovery required",
                field_names1,
                f"Must report Manual recovery required when descriptor write failed; got {field_names1}")
            self.assertNotIn(
                "Rollback pending reconciliation",
                field_names1,
                "Must NOT claim Rollback pending reconciliation when durable descriptor write failed")
            self.assertNotIn(
                "queued for automatic reconciliation",
                field_values1,
                "Must NOT claim rollback is queued for automatic reconciliation when persistence failed")
            self.assertIn(op_fail, field_values1)
            self.assertIn("not guaranteed", field_values1)

            # In-memory retry before restart still works safely and does not double-refund
            balance_before = rows(
                "SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                (GUILD, USER))[0][0]
            rec_in_mem = await TO.reconcile_purchases(bot=bot1)
            self.assertGreaterEqual(rec_in_mem["completed"], 1)
            balance_after = rows(
                "SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                (GUILD, USER))[0][0]
            self.assertEqual(
                balance_after, balance_before,
                "Reconciling incomplete delivery rollback must never trigger a second refund")

            # ── Case 2: Normal persisted descriptor survives simulated process restart ──
            itx2, person2, bot2, guild2 = purchase_ctx(granted_role=r_n2_ok)
            guild2.get_role = lambda rid: roles_map.get(int(rid))

            async def _add2(r, reason=None):
                if r not in person2.roles:
                    person2.roles.append(r)

            async def _rem2(r, reason=None):
                person2.roles = [x for x in person2.roles if x.id != r.id]

            person2.add_roles = AsyncMock(side_effect=_add2)
            person2.remove_roles = AsyncMock(side_effect=_rem2)

            re_mod.rollback_role_inventory_grant = _failing_inventory_rollback
            try:
                await process_purchase(itx2, item_n2_ok)
            finally:
                re_mod.rollback_role_inventory_grant = real_rollback_role

            op_ok = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            op_row_ok = await TO.get_purchase(op_ok)
            self.assertTrue(
                bool(op_row_ok.get("delivery_rollback")),
                "Durable descriptor must be saved in shop_purchase_operations when persistence succeeds")
            embed2 = itx2.response.send_message.await_args.kwargs["embed"]
            self.assertIn(
                "Rollback pending reconciliation",
                [f.name or "" for f in embed2.fields],
                "When durable persistence succeeded, embed may report Rollback pending reconciliation")

            # Simulate a process restart by wiping the in-memory dictionary
            TO._PENDING_DELIVERY_ROLLBACKS.clear()

            # Reconcile after simulated restart: loads descriptor from SQLite and finishes recovery!
            rec_restart = await TO.reconcile_purchases(bot=bot2)
            self.assertGreaterEqual(rec_restart["completed"], 1, str(rec_restart))
            self.assertEqual(
                [e for e in await get_inventory(GUILD, USER, include_empty=False)
                 if e["item_name"] == "N2DurableRestartColor"],
                [],
                "Durable retry after simulated restart must roll back the inventory item")
            person2.remove_roles.assert_awaited_once()
            self.assertNotIn(r_n2_ok, person2.roles)
            self.assertFalse(bool((await TO.get_purchase(op_ok)).get("delivery_rollback")))
        finally:
            shop_mod._deliver_purchase = real_deliver

    async def test_p1_stackable_item_descriptor_clear_failure_no_replay_after_restart(self):
        """Regression P1: Failed final `delivery_rollback=""` clear on a late-refunded
        stackable item must NOT deduct a second unit from subsequent legitimate grants
        after in-memory state is cleared and `reconcile_purchases()` runs."""
        import cogs.shop as shop_mod
        from cogs.shop import process_purchase
        from utils.inventory import give_item, get_inventory_entries as get_inventory

        item_p1 = shop_item(
            "title", price=250, name="P1Title",
            role_id=None, duration_hours=None, stock=5)

        real_deliver = shop_mod._deliver_purchase
        real_update_purchase = TO.update_purchase

        async def _deliver_then_refund(*args, **kwargs):
            last_op = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            execute(
                "UPDATE shop_purchase_operations SET status=? WHERE op_id=?",
                (TO.PURCHASE_UNCERTAIN, last_op))
            await TO.resolve_purchase_operation(
                last_op, action="refund", confirmed=True,
                note="simulated timeout before finalization")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        clear_attempts = {"count": 0}

        async def _fail_descriptor_clear(op_id, **kwargs):
            if kwargs.get("delivery_rollback") == "":
                clear_attempts["count"] += 1
                if clear_attempts["count"] == 1:
                    raise RuntimeError("simulated DB failure clearing delivery_rollback")
            return await real_update_purchase(op_id, **kwargs)

        shop_mod._deliver_purchase = _deliver_then_refund
        try:
            itx, person, bot, guild = purchase_ctx()
            TO.update_purchase = _fail_descriptor_clear
            try:
                await process_purchase(itx, item_p1)
            finally:
                TO.update_purchase = real_update_purchase

            op_id = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            op_row = await TO.get_purchase(op_id)
            self.assertEqual(op_row["status"], TO.PURCHASE_REFUNDED)
            self.assertEqual(op_row["refunded"], 1)
            self.assertTrue(
                bool(op_row.get("delivery_rollback")),
                "Failed clear leaves delivery_rollback populated in SQLite",
            )
            saved_spec = json.loads(op_row["delivery_rollback"])
            self.assertTrue(
                saved_spec.get("inventory_rolled_back"),
                "Atomic item rollback must durably persist inventory_rolled_back=True before clear",
            )
            # Late-delivered unit was rolled back. Since the purchase grant
            # ledger the reversal decrements the stack like `remove_item`
            # does, so an emptied stack is a `quantity=0` row, not a deleted
            # one; the readers (`get_inventory`, `has_item`, title/role
            # entitlement) already treat both the same.
            self.assertEqual(
                rows(
                    "SELECT COALESCE(SUM(quantity),0) FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P1Title'",
                    (GUILD, USER),
                ),
                [(0,)],
            )
            balance_after_refund = rows(
                "SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                (GUILD, USER),
            )[0][0]

            # Grant 2 legitimate new units of the same stackable item
            await give_item(GUILD, USER, "P1Title", 2, item_type="title", source="shop")
            self.assertEqual(
                rows(
                    "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P1Title'",
                    (GUILD, USER),
                ),
                [(2,)],
            )

            # Simulate a process restart by clearing in-memory retry state
            TO._PENDING_DELIVERY_ROLLBACKS.clear()

            # Run startup/periodic reconciliation
            rec = await TO.reconcile_purchases(bot=bot)
            self.assertGreaterEqual(rec["completed"], 1, str(rec))

            # Both legitimate units remain intact
            self.assertEqual(
                rows(
                    "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P1Title'",
                    (GUILD, USER),
                ),
                [(2,)],
                "Reconciling after failed descriptor clear must not deduct a unit from legitimate grants",
            )
            inv_entries = [
                e for e in await get_inventory(GUILD, USER, include_empty=False)
                if e["item_name"] == "P1Title"
            ]
            self.assertEqual(len(inv_entries), 1)
            self.assertEqual(inv_entries[0]["quantity"], 2)

            # No second refund occurred
            self.assertEqual(
                rows(
                    "SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                    (GUILD, USER),
                )[0][0],
                balance_after_refund,
                "Reconciliation must never issue a second refund",
            )

            # Stale descriptor is now resolved
            op_after = await TO.get_purchase(op_id)
            self.assertFalse(
                bool(op_after.get("delivery_rollback")),
                f"Expected delivery_rollback to be cleared, got {op_after.get('delivery_rollback')!r}",
            )
        finally:
            shop_mod._deliver_purchase = real_deliver

    async def test_p2_stackable_item_atomic_rollback_and_progress_persistence_failure(self):
        """Regression P2: A failure between stackable-item inventory rollback and
        durable progress persistence rolls back the SQLite transaction atomically,
        and preserves both independent units and `reward_grants` provenance across retries."""
        import sqlite3
        import cogs.shop as shop_mod
        from cogs.shop import process_purchase
        from utils.inventory import give_item

        # Seed 1 provenance-protected unit + 1 pre-existing independent shop unit (total = 2)
        await give_item(GUILD, USER, "P2AtomicPotion", 1, item_type="potion", source="level_claim")
        execute(
            "INSERT INTO reward_grants (grant_id, guild_id, user_id, claim_id, reward_level, track, kind, item_name, quantity, remaining_quantity, operation_id, created_at) "
            "VALUES ('grant-p2-1', ?, ?, 902, 5, 'shop', 'inventory', 'P2AtomicPotion', 1, 1, 'op-lvl-p2', '2026-01-01T00:00:00+00:00')",
            (GUILD, USER),
        )
        await give_item(GUILD, USER, "P2AtomicPotion", 1, item_type="potion", source="shop")
        self.assertEqual(
            rows(
                "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P2AtomicPotion'",
                (GUILD, USER),
            ),
            [(2,)],
        )

        item_p2 = shop_item(
            "potion", price=100, name="P2AtomicPotion",
            duration_hours=2, multiplier=2.0, stock=5)

        real_deliver = shop_mod._deliver_purchase
        real_update_purchase = TO.update_purchase

        async def _deliver_then_refund(*args, **kwargs):
            last_op = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            execute(
                "UPDATE shop_purchase_operations SET status=? WHERE op_id=?",
                (TO.PURCHASE_UNCERTAIN, last_op))
            await TO.resolve_purchase_operation(
                last_op, action="refund", confirmed=True,
                note="simulated timeout before finalization")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        tx_progress_fail_once = {"failed": False}

        async def _fail_tx_progress_once(op_id, **kwargs):
            raw_dr = kwargs.get("delivery_rollback")
            if (
                kwargs.get("db") is not None
                and raw_dr
                and json.loads(raw_dr).get("inventory_rolled_back")
                and not tx_progress_fail_once["failed"]
            ):
                tx_progress_fail_once["failed"] = True
                raise sqlite3.OperationalError("simulated progress write failure inside atomic tx")
            return await real_update_purchase(op_id, **kwargs)

        shop_mod._deliver_purchase = _deliver_then_refund
        try:
            itx, person, bot, guild = purchase_ctx()
            TO.update_purchase = _fail_tx_progress_once
            try:
                await process_purchase(itx, item_p2)
            finally:
                TO.update_purchase = real_update_purchase

            op_id = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            op_row = await TO.get_purchase(op_id)
            # Because the progress write inside the shared transaction failed,
            # the inventory decrement was rolled back atomically (quantity stays 3:
            # 2 pre-existing + 1 late-delivered) and inventory_rolled_back is False.
            self.assertEqual(
                rows(
                    "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P2AtomicPotion'",
                    (GUILD, USER),
                ),
                [(3,)],
                "Failed progress write inside atomic tx must roll back the inventory decrement",
            )
            saved_spec = json.loads(op_row["delivery_rollback"])
            self.assertFalse(saved_spec.get("inventory_rolled_back"))

            # Grant 2 more legitimate independent units before restart reconciliation (total = 5)
            await give_item(GUILD, USER, "P2AtomicPotion", 2, item_type="potion", source="shop")
            self.assertEqual(
                rows(
                    "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P2AtomicPotion'",
                    (GUILD, USER),
                ),
                [(5,)],
            )

            # Simulate restart and reconcile: removes exactly the 1 late-delivered unit (5 -> 4)
            TO._PENDING_DELIVERY_ROLLBACKS.clear()
            rec1 = await TO.reconcile_purchases(bot=bot)
            self.assertGreaterEqual(rec1["completed"], 1, str(rec1))
            self.assertEqual(
                rows(
                    "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P2AtomicPotion'",
                    (GUILD, USER),
                ),
                [(4,)],
                "Reconciliation must remove only the 1 late-delivered unit and preserve all 4 legitimate units",
            )
            self.assertEqual(
                rows(
                    "SELECT remaining_quantity FROM reward_grants WHERE guild_id=? AND user_id=?"
                    " AND item_name='P2AtomicPotion'"
                    " AND COALESCE(grant_source,'level_reward')='level_reward'",
                    (GUILD, USER),
                ),
                [(1,)],
                "Reward provenance must remain completely intact",
            )
            # The unit came back through the purchase grant, not the stack
            # size: the op's grant is spent and marked reversed exactly once.
            self.assertEqual(
                rows(
                    "SELECT remaining_quantity, reversed_at IS NOT NULL FROM reward_grants"
                    " WHERE operation_id=? AND grant_source='shop_purchase'",
                    (op_id,),
                ),
                [(0, 1)],
            )
            self.assertFalse(bool((await TO.get_purchase(op_id)).get("delivery_rollback")))
        finally:
            shop_mod._deliver_purchase = real_deliver

    async def test_p3_deleted_discord_role_retires_late_rollback_marker_without_stalling_cleanup(self):
        """Regression P3: When a Discord role no longer exists in the guild,
        late-rollback retry markers are retired only after inventory and equip
        compensation have completed, without inferring deletion from lookup errors
        and without stalling `cleanup_expired_holdings(bot, limit=1)`."""
        import cogs.shop as shop_mod
        from cogs.shop import process_purchase

        r_del = role_stub(98031, "DeletedLateColor")
        r_next = role_stub(98032, "NextExpiredRole")
        roles_map = {r_del.id: r_del, r_next.id: r_next}

        item_p3 = shop_item(
            "color", price=200, name="DeletedLateColor",
            role_id=r_del.id, duration_hours=None, stock=5)

        real_deliver = shop_mod._deliver_purchase

        async def _deliver_then_refund(*args, **kwargs):
            last_op = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            execute(
                "UPDATE shop_purchase_operations SET status=? WHERE op_id=?",
                (TO.PURCHASE_UNCERTAIN, last_op))
            await TO.resolve_purchase_operation(
                last_op, action="refund", confirmed=True,
                note="simulated timeout before finalization")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        shop_mod._deliver_purchase = _deliver_then_refund
        try:
            itx, person, bot, guild = purchase_ctx(granted_role=r_del)
            guild.get_role = lambda rid: roles_map.get(int(rid))

            async def _add(r, reason=None):
                if r not in person.roles:
                    person.roles.append(r)

            person.add_roles = AsyncMock(side_effect=_add)
            person.remove_roles = AsyncMock(side_effect=RuntimeError("Discord 503 during initial rollback"))

            await process_purchase(itx, item_p3)
        finally:
            shop_mod._deliver_purchase = real_deliver

        op_id = rows(
            "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
        )[0][0]
        op_row = await TO.get_purchase(op_id)
        spec = json.loads(op_row["delivery_rollback"])
        self.assertTrue(spec["inventory_rolled_back"])
        self.assertTrue(spec["equip_reconciled"])
        self.assertFalse(spec["role_reconciled"])
        marker_key = spec["retry_entry_key"]
        self.assertTrue(marker_key.startswith("h:"))

        # 1) Cache miss (`get_role` returns None) WITHOUT usable HTTP confirmation:
        # late-rollback marker MUST remain (`removed == 0, kept == 1`).
        roles_map.pop(r_del.id, None)
        res_cache_miss = await TO.cleanup_expired_holdings(bot, limit=1)
        self.assertEqual(res_cache_miss["removed"], 0, str(res_cache_miss))
        self.assertEqual(res_cache_miss["kept"], 1, str(res_cache_miss))
        self.assertTrue(bool((await TO.get_purchase(op_id)).get("delivery_rollback")))

        # 2) `fetch_role()` raising a transient HTTP error (503) or Unknown Guild (10004):
        # never infer role deletion; marker MUST remain.
        import discord
        resp_503 = SimpleNamespace(status=503, reason="Service Unavailable")
        resp_404 = SimpleNamespace(status=404, reason="Not Found")

        async def _fetch_role_503(rid):
            raise discord.HTTPException(resp_503, "Temporary Discord outage")

        guild.fetch_role = _fetch_role_503
        res_http_err = await TO.cleanup_expired_holdings(bot, limit=1)
        self.assertEqual(res_http_err["removed"], 0, str(res_http_err))
        self.assertEqual(res_http_err["kept"], 1, str(res_http_err))
        self.assertTrue(
            any("role lookup failed" in e for e in res_http_err["errors"]),
            str(res_http_err),
        )

        async def _fetch_role_unknown_guild(rid):
            raise discord.NotFound(resp_404, {"code": 10004, "message": "Unknown Guild"})

        guild.fetch_role = _fetch_role_unknown_guild
        res_unknown_guild = await TO.cleanup_expired_holdings(bot, limit=1)
        self.assertEqual(res_unknown_guild["removed"], 0, str(res_unknown_guild))
        self.assertEqual(res_unknown_guild["kept"], 1, str(res_unknown_guild))
        self.assertTrue(
            any("role lookup failed" in e for e in res_unknown_guild["errors"]),
            str(res_unknown_guild),
        )

        # 3) Even when `fetch_role()` confirms Unknown Role (`10011`), if
        # `inventory_rolled_back` is False on the linked op, `expire_one` /
        # `cleanup_expired_holdings` MUST NOT retire the marker.
        async def _fetch_role_unknown_role(rid):
            if int(rid) == r_del.id:
                raise discord.NotFound(resp_404, {"code": 10011, "message": "Unknown Role"})
            return roles_map.get(int(rid))

        guild.fetch_role = _fetch_role_unknown_role
        import utils.reward_engine as re_mod
        unready_spec = dict(spec, inventory_rolled_back=False)
        await TO.update_purchase(op_id, delivery_rollback=json.dumps(unready_spec))
        TO._PENDING_DELIVERY_ROLLBACKS[op_id] = dict(unready_spec)
        real_rollback_role = re_mod.rollback_role_inventory_grant

        async def _fail_role_inv_rollback(*args, **kwargs):
            return False

        re_mod.rollback_role_inventory_grant = _fail_role_inv_rollback
        try:
            res_unready = await TO.cleanup_expired_holdings(bot, limit=1)
        finally:
            re_mod.rollback_role_inventory_grant = real_rollback_role
        self.assertEqual(res_unready["removed"], 0)
        self.assertGreaterEqual(res_unready["kept"], 1)
        self.assertTrue(
            any("inventory or equip rollback pending" in e for e in res_unready["errors"]),
            str(res_unready),
        )

        # Restore completed inventory/equip flags
        await TO.update_purchase(op_id, delivery_rollback=json.dumps(spec))
        TO._PENDING_DELIVERY_ROLLBACKS[op_id] = dict(spec)

        # 4) If `get_role` itself raises a transient error, never infer deletion: keep the marker
        def _broken_get_role(rid):
            if int(rid) == r_del.id:
                raise RuntimeError("transient cache lookup failure")
            return roles_map.get(int(rid))

        guild.get_role = _broken_get_role
        res_err = await TO.cleanup_expired_holdings(bot, limit=1)
        self.assertEqual(res_err["removed"], 0)
        self.assertEqual(res_err["kept"], 1)
        self.assertTrue(
            any("role lookup failed" in e for e in res_err["errors"]),
            str(res_err),
        )

        # 5) Unknown Role (`10011`) from `fetch_role()` once prerequisites are satisfied:
        # `cleanup_expired_holdings(bot, limit=1)` retires the late-rollback marker
        # and clears the purchase journal's `delivery_rollback` descriptor!
        guild.get_role = lambda rid: roles_map.get(int(rid))
        guild.fetch_role = _fetch_role_unknown_role
        res_deleted = await TO.cleanup_expired_holdings(bot, limit=1)
        self.assertEqual(res_deleted["removed"], 1, str(res_deleted))
        self.assertEqual(res_deleted["kept"], 0, str(res_deleted))
        self.assertEqual(res_deleted["errors"], [])
        self.assertFalse(bool((await TO.get_purchase(op_id)).get("delivery_rollback")))
        self.assertNotIn(r_del, person.roles)

        # Add a second normal expired holding behind the 1970 late-rollback marker
        person.roles.append(r_next)
        h2_id = await TO.grant_timed_holding(
            GUILD,
            USER,
            "NextExpiredRole",
            expires_at="2000-01-01T00:00:00+00:00",
            role_id=r_next.id,
            category="Color",
        )

        # 6) Next `cleanup_expired_holdings(bot, limit=1)` is no longer blocked and retires h2_id!
        async def _rem_next(r, reason=None):
            person.roles = [x for x in person.roles if x.id != r.id]

        person.remove_roles = AsyncMock(side_effect=_rem_next)
        res_next = await TO.cleanup_expired_holdings(bot, limit=1)
        self.assertEqual(res_next["removed"], 1, str(res_next))
        self.assertEqual(res_next["kept"], 0, str(res_next))
        self.assertEqual(rows("SELECT id FROM timed_holdings WHERE id=?", (h2_id,)), [])

        # 7) Also verify `fetch_roles()` omitting the role ID confirms deletion (`role_deleted=True`)
        delattr(guild, "fetch_role")

        async def _fetch_roles_omitting_deleted():
            return [r_next]

        guild.fetch_roles = _fetch_roles_omitting_deleted
        resolved_role, is_deleted, lookup_err = await TO._resolve_guild_role(guild, r_del.id)
        self.assertIsNone(resolved_role)
        self.assertTrue(is_deleted)
        self.assertIsNone(lookup_err)

    async def test_p4_stackable_item_concurrent_and_stale_spec_replay_never_double_deducts(self):
        """Regression P4: Concurrent `compensate_late_delivery` calls and replayed stale
        specifications never deduct a second (legitimate) stackable unit or resurrect
        a cleared `delivery_rollback` descriptor."""
        import asyncio
        import sqlite3
        import cogs.shop as shop_mod
        from cogs.shop import process_purchase
        from utils.inventory import give_item

        item_p4 = shop_item(
            "potion", price=100, name="P4RacePotion",
            duration_hours=2, multiplier=2.0, stock=5)

        real_deliver = shop_mod._deliver_purchase
        real_compensate = TO.compensate_late_delivery

        async def _deliver_then_refund(*args, **kwargs):
            last_op = rows(
                "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
            )[0][0]
            execute(
                "UPDATE shop_purchase_operations SET status=? WHERE op_id=?",
                (TO.PURCHASE_UNCERTAIN, last_op))
            await TO.resolve_purchase_operation(
                last_op, action="refund", confirmed=True,
                note="simulated timeout before finalization")
            res = await shop_mod._deliver_purchase_effects(*args, **kwargs)
            return res

        async def _defer_initial_compensation(op_id, spec=None, **kwargs):
            return {
                "complete": False,
                "durable_persisted": True,
                "error": "deferred to exercise concurrent race",
            }

        shop_mod._deliver_purchase = _deliver_then_refund
        TO.compensate_late_delivery = _defer_initial_compensation
        try:
            itx, person, bot, guild = purchase_ctx()
            await process_purchase(itx, item_p4)
        finally:
            shop_mod._deliver_purchase = real_deliver
            TO.compensate_late_delivery = real_compensate

        op_id = rows(
            "SELECT op_id FROM shop_purchase_operations ORDER BY rowid DESC LIMIT 1"
        )[0][0]
        balance_after_refund = rows(
            "SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
            (GUILD, USER),
        )[0][0]

        # Grant 2 legitimate units after the 1 late-delivered unit (total = 3; owed rollback = 1 -> final must be 2)
        await give_item(GUILD, USER, "P4RacePotion", 2, item_type="potion", source="shop")
        self.assertEqual(
            rows(
                "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P4RacePotion'",
                (GUILD, USER),
            ),
            [(3,)],
        )

        op_row_initial = await TO.get_purchase(op_id)
        stale_spec = json.loads(op_row_initial["delivery_rollback"])
        self.assertFalse(stale_spec.get("inventory_rolled_back"))

        # (A) Coordinate 3 concurrent calls via asyncio.gather so all 3 read initial state before BEGIN IMMEDIATE
        real_get_purchase = TO.get_purchase
        entered = 0
        all_entered = asyncio.Event()

        async def _barrier_get_purchase(oid):
            nonlocal entered
            res = await real_get_purchase(oid)
            if str(oid) == str(op_id) and entered < 3:
                entered += 1
                if entered == 3:
                    all_entered.set()
                await all_entered.wait()
            return res

        TO.get_purchase = _barrier_get_purchase
        try:
            concurrent_results = await asyncio.gather(
                TO.compensate_late_delivery(op_id, dict(stale_spec), bot=bot),
                TO.compensate_late_delivery(op_id, None, bot=bot),
                TO.compensate_late_delivery(op_id, dict(stale_spec), bot=bot),
            )
        finally:
            TO.get_purchase = real_get_purchase

        self.assertEqual([r["complete"] for r in concurrent_results], [True, True, True])
        self.assertEqual(
            rows(
                "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P4RacePotion'",
                (GUILD, USER),
            ),
            [(2,)],
            "3 concurrent compensations must deduct only 1 unit and preserve both legitimate units",
        )
        self.assertIsNone((await TO.get_purchase(op_id)).get("delivery_rollback"))

        # (B) Replay previously captured stale specification after completion & simulated restart:
        # must not mutate inventory or resurrect the cleared descriptor.
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        replay1 = await TO.compensate_late_delivery(op_id, dict(stale_spec), bot=bot)
        replay2 = await TO.compensate_late_delivery(op_id, dict(stale_spec), bot=bot)
        self.assertTrue(replay1["complete"])
        self.assertTrue(replay2["complete"])
        self.assertEqual(
            rows(
                "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P4RacePotion'",
                (GUILD, USER),
            ),
            [(2,)],
            "Replaying a stale specification after completion must not deduct legitimate units",
        )
        self.assertIsNone((await TO.get_purchase(op_id)).get("delivery_rollback"))
        self.assertNotIn(op_id, TO._PENDING_DELIVERY_ROLLBACKS)
        self.assertEqual(
            rows(
                "SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                (GUILD, USER),
            )[0][0],
            balance_after_refund,
            "Stale replay must never issue a second refund",
        )

        # (C) Missing/unpersisted descriptor (`SQL NULL` without in-memory `_durable_unpersisted`)
        # or malformed non-empty descriptor must fail closed without mutating inventory or recreating descriptor.
        execute("UPDATE shop_purchase_operations SET delivery_rollback=NULL WHERE op_id=?", (op_id,))
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        absent_res = await TO.compensate_late_delivery(op_id, dict(stale_spec), bot=bot)
        self.assertFalse(absent_res["complete"])
        self.assertFalse(absent_res["durable_persisted"])
        self.assertEqual(
            rows(
                "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P4RacePotion'",
                (GUILD, USER),
            ),
            [(2,)],
        )
        self.assertIsNone((await TO.get_purchase(op_id)).get("delivery_rollback"))

        execute("UPDATE shop_purchase_operations SET delivery_rollback='{corrupt-json' WHERE op_id=?", (op_id,))
        corrupt_res = await TO.compensate_late_delivery(op_id, dict(stale_spec), bot=bot)
        self.assertFalse(corrupt_res["complete"])
        self.assertFalse(corrupt_res["durable_persisted"])
        self.assertEqual(
            rows(
                "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='P4RacePotion'",
                (GUILD, USER),
            ),
            [(2,)],
        )

    async def test_p5_late_rollback_prereqs_complete_fails_closed_on_corrupt_json_or_lookup_failure(self):
        """Regression P5: `_late_rollback_prereqs_complete()` returns False when
        stored non-empty rollback JSON is malformed or when rollback state cannot
        be read, while returning True once prerequisites are satisfied or no
        rollback is pending."""
        op_id = await TO.open_purchase(
            guild_id=GUILD,
            user_id=USER,
            item_id=501,
            item_name="P5Role",
            currency="main",
            amount=100,
        )
        await TO.update_purchase(op_id, status=TO.PURCHASE_REFUNDED, refunded=1)

        # 1) Confirmed no pending rollback -> True
        self.assertTrue(await TO._late_rollback_prereqs_complete(op_id))
        self.assertTrue(await TO._late_rollback_prereqs_complete(None, entry_key="h:9999"))

        # 2) Malformed non-empty JSON in delivery_rollback -> False (both op_id and entry_key paths)
        execute(
            "UPDATE shop_purchase_operations SET delivery_rollback='{not-valid-json' WHERE op_id=?",
            (op_id,),
        )
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        self.assertFalse(await TO._late_rollback_prereqs_complete(op_id))
        self.assertFalse(await TO._late_rollback_prereqs_complete(None, entry_key="h:9999"))

        # 3) Lookup/read failure (`get_purchase` raising or missing op_id row) -> False
        self.assertFalse(await TO._late_rollback_prereqs_complete("nonexistent-op-id"))
        real_get_purchase = TO.get_purchase

        async def _failing_get_purchase(oid):
            raise RuntimeError("simulated DB read error")

        TO.get_purchase = _failing_get_purchase
        try:
            self.assertFalse(await TO._late_rollback_prereqs_complete(op_id))
        finally:
            TO.get_purchase = real_get_purchase

        # 4) Valid pending rollback with satisfied prerequisites -> True, and cleared rollback -> True
        valid_spec = {
            "guild_id": GUILD,
            "user_id": USER,
            "item_name": "P5Role",
            "internal_type": "role",
            "retry_entry_key": "h:9999",
            "inventory_rolled_back": True,
            "equip_reconciled": True,
            "role_reconciled": False,
        }
        await TO.update_purchase(op_id, delivery_rollback=json.dumps(valid_spec))
        self.assertTrue(await TO._late_rollback_prereqs_complete(op_id))
        self.assertTrue(await TO._late_rollback_prereqs_complete(None, entry_key="h:9999"))

        await TO.update_purchase(op_id, delivery_rollback="")
        self.assertTrue(await TO._late_rollback_prereqs_complete(op_id))
        self.assertTrue(await TO._late_rollback_prereqs_complete(None, entry_key="h:9999"))


    # ── Audit P6–P13: full compensation-branch crash/race matrix ─────────

    async def test_p6_permanent_role_concurrent_compensation_preserves_legitimate_units(self):
        """Regression P6: two compensations that both read `inventory_rolled_back=False`
        must not each decrement the permanent-role inventory row.

        The durable journal state is re-read inside `BEGIN IMMEDIATE` by
        `rollback_role_inventory_grant(..., tx_guard=...)`, and the progress flag is
        written on that same transaction, so the second invocation observes the first
        one's committed progress and performs no inventory mutation.
        """
        import asyncio
        import utils.reward_engine as re_mod
        from utils.inventory import give_item

        name = "P6PermRoleColor"
        rid = 96001
        role = role_stub(rid, name)
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        guild.get_role = lambda r: role if int(r) == rid else None
        person.remove_roles = AsyncMock()

        await give_item(GUILD, USER, name, 1, item_type="role", source="shop")
        delivered = rows(
            "SELECT id, quantity, item_type, source, metadata, created_at, updated_at "
            "FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name=?",
            (GUILD, USER, name))[0]
        op_id = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=7701, item_name=name,
            currency="balance", amount=200)
        await TO.update_purchase(op_id, status=TO.PURCHASE_REFUNDED, refunded=1)
        stale_spec = {
            "guild_id": GUILD,
            "user_id": USER,
            "item_id": 7701,
            "item_name": name,
            "internal_type": "role",
            "category": "Color",
            "role_id": rid,
            "role_added": False,
            "prior_inventory": None,
            "delivered_inventory": list(delivered),
            "inventory_rolled_back": False,
            "equip_reconciled": False,
            "role_reconciled": False,
        }
        await TO.record_pending_delivery_rollback(op_id, stale_spec, bot=bot)
        balance_before = rows(
            "SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
            (GUILD, USER))[0][0]

        # Two legitimate, independently granted units with reward provenance.
        await give_item(GUILD, USER, name, 2, item_type="role", source="level_claim")
        execute(
            "INSERT INTO reward_grants (grant_id, guild_id, user_id, claim_id, reward_level,"
            " track, kind, item_name, quantity, remaining_quantity, unattributed,"
            " operation_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?)",
            ("p6-claim", GUILD, USER, 7701, 5, "levels", "inventory", name, 2, 2,
             "p6-op", "2026-01-01T00:00:00+00:00"))
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=?"
                 " AND item_name=?", (GUILD, USER, name)),
            [(3,)])

        real_gp = TO.get_purchase
        real_rb = re_mod.rollback_role_inventory_grant
        state = {"reads": 0, "rb": 0}
        both_read = asyncio.Event()
        first_done = asyncio.Event()

        async def _gp(oid):
            res = await real_gp(oid)
            if str(oid) == str(op_id) and state["reads"] < 2:
                state["reads"] += 1
                if state["reads"] == 2:
                    both_read.set()
                await both_read.wait()
            return res

        async def _rb(gid, uid, iname, **kw):
            state["rb"] += 1
            if state["rb"] == 1:
                ok = await real_rb(gid, uid, iname, **kw)
                first_done.set()
                return ok
            await first_done.wait()
            return await real_rb(gid, uid, iname, **kw)

        TO.get_purchase = _gp
        re_mod.rollback_role_inventory_grant = _rb
        try:
            res1, res2 = await asyncio.gather(
                TO.compensate_late_delivery(op_id, dict(stale_spec), bot=bot),
                TO.compensate_late_delivery(op_id, dict(stale_spec), bot=bot),
            )
        finally:
            TO.get_purchase = real_gp
            re_mod.rollback_role_inventory_grant = real_rb

        self.assertTrue(res1["complete"], str(res1))
        self.assertTrue(res2["complete"], str(res2))
        # Exactly ONE unit refunded (the late delivery); both legitimate units kept.
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=?"
                 " AND item_name=?", (GUILD, USER, name)),
            [(2,)],
            "concurrent permanent-role compensations deducted a legitimate unit")
        self.assertEqual(
            rows("SELECT remaining_quantity FROM reward_grants WHERE grant_id='p6-claim'"),
            [(2,)],
            "reward provenance for independently granted units was modified")
        self.assertEqual(
            rows("SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                 (GUILD, USER))[0][0],
            balance_before,
            "compensation changed the member's balance")
        # Assert the *raw* durable value: the normalized `delivery_rollback`
        # field is None for both SQL NULL and the cleared empty-string
        # sentinel, so it cannot prove which state was persisted.
        raw_after = (await TO.get_purchase(op_id))["_raw_delivery_rollback"]
        self.assertEqual(
            raw_after, "",
            f"durable descriptor was not cleared to the sentinel (raw={raw_after!r})")
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations "
                 "WHERE op_id=?", (op_id,)),
            [("",)],
            "the persisted delivery_rollback column does not hold the sentinel")

    async def test_p7_xp_boost_stale_spec_replay_deletes_exactly_one_row(self):
        """Regression P7: a caller holding a stale specification must not delete a
        second XP-boost row that belongs to an independent (legitimate) grant."""
        exp = "2099-01-01T00:00:00+00:00"
        op_id = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=7702, item_name="P7RaceBoost",
            currency="balance", amount=100)
        # The shop row records its originating operation, exactly as the real
        # grant path writes it; the level_claim row is an independent grant.
        execute(
            "INSERT INTO leveling_active_boosts"
            " (guild_id, user_id, multiplier, expires_at, source, origin_op_id)"
            " VALUES (?,?,2.0,?,'level_claim',NULL), (?,?,2.0,?,'shop',?)",
            (GUILD, USER, exp, GUILD, USER, exp, str(op_id)))
        await TO.update_purchase(op_id, status=TO.PURCHASE_REFUNDED, refunded=1)
        stale_spec = {
            "guild_id": GUILD,
            "user_id": USER,
            "item_id": 7702,
            "item_name": "P7RaceBoost",
            "internal_type": "xp_boost",
            "boost_id": None,
            "boost_expires_at": exp,
            "inventory_rolled_back": False,
            "equip_reconciled": False,
            "role_reconciled": False,
        }
        await TO.record_pending_delivery_rollback(op_id, stale_spec, bot=None)

        # First invocation completes and durably clears the descriptor.
        res1 = await TO.compensate_late_delivery(op_id, dict(stale_spec))
        self.assertTrue(res1["complete"], str(res1))
        remaining = rows(
            "SELECT id, source FROM leveling_active_boosts"
            " WHERE guild_id=? AND user_id=?", (GUILD, USER))
        self.assertEqual(len(remaining), 1, f"first pass deleted too much: {remaining}")
        self.assertEqual(remaining[0][1], "level_claim")

        # Second invocation: a caller whose snapshot predates the completion.
        stale_row = dict(await TO.get_purchase(op_id))
        self.assertEqual(stale_row["_raw_delivery_rollback"], "")
        stale_row["_raw_delivery_rollback"] = json.dumps(stale_spec)
        stale_row["delivery_rollback"] = json.dumps(stale_spec)
        real_gp = TO.get_purchase
        calls = {"n": 0}

        async def _stale_once(oid):
            calls["n"] += 1
            if calls["n"] == 1:
                return dict(stale_row)
            return await real_gp(oid)

        TO.get_purchase = _stale_once
        try:
            res2 = await TO.compensate_late_delivery(op_id, dict(stale_spec))
        finally:
            TO.get_purchase = real_gp

        self.assertTrue(res2["complete"], str(res2))
        remaining = rows(
            "SELECT id, source FROM leveling_active_boosts"
            " WHERE guild_id=? AND user_id=?", (GUILD, USER))
        self.assertEqual(
            len(remaining), 1,
            f"a stale specification deleted a second boost row: {remaining}")
        self.assertEqual(remaining[0][1], "level_claim",
                         "the legitimate boost row was deleted")
        self.assertEqual(
            (await TO.get_purchase(op_id))["_raw_delivery_rollback"], "",
            "a stale invocation resurrected a cleared descriptor")

    async def test_p8_concurrent_role_rollback_creates_one_retry_marker(self):
        """Regression P8: concurrent role compensations must not each create a
        `1970` late-rollback retry marker for the same operation."""
        import asyncio

        rid = 96002
        role = role_stub(rid, "P8MarkerRole")
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        guild.get_role = lambda r: role if int(r) == rid else None
        person.remove_roles = AsyncMock(side_effect=RuntimeError("Discord 503"))

        op_id = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=7703, item_name="P8MarkerRole",
            currency="balance", amount=100)
        await TO.update_purchase(op_id, status=TO.PURCHASE_REFUNDED, refunded=1)
        stale_spec = {
            "guild_id": GUILD,
            "user_id": USER,
            "item_id": 7703,
            "item_name": "P8MarkerRole",
            "internal_type": "role",
            "category": "Color",
            "role_id": rid,
            "role_added": True,
            "prior_inventory": None,
            "delivered_inventory": self._role_snapshot(rid),
            "inventory_rolled_back": True,
            "equip_reconciled": True,
            "role_reconciled": False,
        }
        await TO.record_pending_delivery_rollback(op_id, stale_spec, bot=bot)

        real_gp = TO.get_purchase
        state = {"reads": 0}
        both_read = asyncio.Event()

        async def _gp(oid):
            res = await real_gp(oid)
            if str(oid) == str(op_id) and state["reads"] < 2:
                state["reads"] += 1
                if state["reads"] == 2:
                    both_read.set()
                await both_read.wait()
            return res

        TO.get_purchase = _gp
        try:
            await asyncio.gather(
                TO.compensate_late_delivery(op_id, dict(stale_spec), bot=bot),
                TO.compensate_late_delivery(op_id, dict(stale_spec), bot=bot),
            )
        finally:
            TO.get_purchase = real_gp

        markers = rows(
            "SELECT id, metadata FROM timed_holdings WHERE source='shop_late_rollback'")
        self.assertEqual(
            len(markers), 1,
            f"expected exactly one retry marker, found {markers}")
        spec_row = await TO.get_purchase(op_id)
        self.assertIsNotNone(spec_row.get("delivery_rollback"))
        persisted = json.loads(spec_row["delivery_rollback"])
        self.assertEqual(persisted.get("retry_entry_key"), f"h:{markers[0][0]}",
                         "durable descriptor does not reference the retry marker")

    async def test_p9_failing_late_markers_do_not_starve_ordinary_expiry_cleanup(self):
        """Regression P9: permanently failing late-rollback markers sort first in
        `expired_holdings`; a cleanup pass bounded by `limit` must still retire
        unrelated ordinary expired holdings instead of starving them."""
        rid_fail1, rid_fail2, rid_ok = 96010, 96011, 96012
        r_fail1 = role_stub(rid_fail1, "P9FailOne")
        r_fail2 = role_stub(rid_fail2, "P9FailTwo")
        r_ok = role_stub(rid_ok, "P9Ordinary")
        itx, person, bot, guild = purchase_ctx()
        roles_map = {rid_fail1: r_fail1, rid_fail2: r_fail2, rid_ok: r_ok}
        guild.get_role = lambda rid: roles_map.get(int(rid))
        person.roles.extend([r_fail1, r_fail2, r_ok])

        async def _selective_remove(role_obj, reason=None):
            if role_obj.id in (rid_fail1, rid_fail2):
                raise RuntimeError("Discord 503 on retry marker role")
            if role_obj in person.roles:
                person.roles.remove(role_obj)

        person.remove_roles = AsyncMock(side_effect=_selective_remove)

        for rid, name in ((rid_fail1, "P9FailOne"), (rid_fail2, "P9FailTwo")):
            await TO.grant_timed_holding(
                GUILD, USER, name,
                expires_at="1970-01-01T00:00:00+00:00",
                role_id=rid,
                source="shop_late_rollback",
                metadata={"late_rollback": True},
            )
        ordinary_id = await TO.grant_timed_holding(
            GUILD, USER, "P9Ordinary",
            expires_at="2000-01-01T00:00:00+00:00",
            role_id=rid_ok,
            source="shop")

        res = await TO.cleanup_expired_holdings(bot, limit=2)
        self.assertEqual(
            rows("SELECT id FROM timed_holdings WHERE id=?", (ordinary_id,)),
            [],
            f"ordinary expired holding was starved by failing late markers: {res}")
        self.assertGreaterEqual(res["removed"], 1, str(res))
        self.assertEqual(
            len(rows("SELECT id FROM timed_holdings WHERE source='shop_late_rollback'")),
            2,
            "failing late-rollback markers must be kept for retry")

    async def test_p10_unrelated_corrupt_descriptor_does_not_block_valid_marker(self):
        """P10: a corrupt `delivery_rollback` row must not authorize retiring its own
        marker, but must not block an unrelated marker whose own state is intact."""
        corrupt_op = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=7710,
            item_name="P10CorruptItem", currency="balance", amount=50)
        await TO.update_purchase(
            corrupt_op, status=TO.PURCHASE_REFUNDED, refunded=1)
        execute(
            "UPDATE shop_purchase_operations SET delivery_rollback='{corrupt'"
            " WHERE op_id=?", (corrupt_op,))

        valid_op = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=7711,
            item_name="P10ValidRole", currency="balance", amount=50)
        await TO.update_purchase(
            valid_op, status=TO.PURCHASE_REFUNDED, refunded=1,
            delivery_rollback=json.dumps({
                "guild_id": GUILD,
                "user_id": USER,
                "item_name": "P10ValidRole",
                "internal_type": "role",
                "retry_entry_key": "h:96050",
                "inventory_rolled_back": True,
                "equip_reconciled": True,
                "role_reconciled": False,
            }))
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        self.assertTrue(
            await TO._late_rollback_prereqs_complete(None, entry_key="h:96050"),
            "an unrelated corrupt descriptor blocked a valid, independently "
            "resolvable marker")

        # The corrupt descriptor must still block its OWN marker: same guild/user/item.
        execute(
            "UPDATE shop_purchase_operations SET item_name='P10CorruptItem'"
            " WHERE op_id=?", (corrupt_op,))
        blocker = await TO.grant_timed_holding(
            GUILD, USER, "P10CorruptItem",
            expires_at="1970-01-01T00:00:00+00:00",
            source="shop_late_rollback",
            metadata={"late_rollback": True, "op_id": corrupt_op})
        self.assertFalse(
            await TO._late_rollback_prereqs_complete(None, entry_key=f"h:{blocker}"),
            "a corrupt descriptor must not allow its own marker to be retired")
        self.assertFalse(
            await TO._late_rollback_prereqs_complete(corrupt_op),
            "a corrupt descriptor must fail closed on the op_id path")

    async def test_p11_stale_invocation_cannot_resurrect_cleared_descriptor(self):
        """Regression P11: an invocation started before a completed rollback cleared
        the descriptor must not write its stale specification back."""
        rid = 96020
        role = role_stub(rid, "P11StaleColor")
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        guild.get_role = lambda r: role if int(r) == rid else None
        person.remove_roles = AsyncMock(side_effect=RuntimeError("Discord 403"))

        op_id = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=7720, item_name="P11StaleColor",
            currency="balance", amount=100)
        await TO.update_purchase(
            op_id, status=TO.PURCHASE_REFUNDED, refunded=1,
            delivery_rollback="")
        stale_row = {
            "op_id": op_id,
            "guild_id": GUILD,
            "user_id": USER,
            "item_id": 7720,
            "item_name": "P11StaleColor",
            "currency": "balance",
            "amount": 100,
            "stock_reserved": 0,
            "charged": 1,
            "refunded": 1,
            "stock_returned": 0,
            "status": TO.PURCHASE_REFUNDED,
            "detail": None,
            "history_id": None,
            "delivery_rollback": json.dumps({
                "guild_id": GUILD,
                "user_id": USER,
                "item_id": 7720,
                "item_name": "P11StaleColor",
                "internal_type": "role",
                "role_id": rid,
                "role_added": True,
                "inventory_rolled_back": True,
                "equip_reconciled": True,
                "role_reconciled": False,
            }),
            "_raw_delivery_rollback": json.dumps({
                "guild_id": GUILD,
                "user_id": USER,
                "item_id": 7720,
                "item_name": "P11StaleColor",
                "internal_type": "role",
                "role_id": rid,
                "role_added": True,
                "inventory_rolled_back": True,
                "equip_reconciled": True,
                "role_reconciled": False,
            }),
        }

        real_gp = TO.get_purchase
        calls = {"n": 0}

        async def _stale_once(oid):
            calls["n"] += 1
            if calls["n"] == 1:
                return dict(stale_row)
            return await real_gp(oid)

        TO.get_purchase = _stale_once
        try:
            res = await TO.compensate_late_delivery(
                op_id, dict(json.loads(stale_row["delivery_rollback"])), bot=bot)
        finally:
            TO.get_purchase = real_gp

        self.assertTrue(res["complete"], str(res))
        self.assertEqual(
            (await TO.get_purchase(op_id))["_raw_delivery_rollback"], "",
            "a stale invocation resurrected an already-cleared descriptor")
        self.assertNotIn(op_id, TO._PENDING_DELIVERY_ROLLBACKS)
        self.assertEqual(
            rows("SELECT id FROM timed_holdings WHERE source='shop_late_rollback'"),
            [],
            "a stale invocation created a retry marker for completed work")

    async def test_p12_permanent_role_fails_closed_when_descriptor_absent(self):
        """Regression P12: when the durable descriptor is genuinely absent and no
        failed-persistence marker explains it, the permanent-role branch must not
        mutate inventory on the strength of a stale caller-supplied specification."""
        import utils.reward_engine as re_mod

        name = "P12AbsentDescriptorRole"
        rid = 96030
        role = role_stub(rid, name)
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        guild.get_role = lambda r: role if int(r) == rid else None
        person.remove_roles = AsyncMock()

        from utils.inventory import give_item
        await give_item(GUILD, USER, name, 1, item_type="role", source="shop")
        op_id = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=7730, item_name=name,
            currency="balance", amount=100)
        await TO.update_purchase(op_id, status=TO.PURCHASE_REFUNDED, refunded=1)
        # Durable descriptor is SQL NULL: nothing was ever persisted.
        self.assertIsNone(
            (await TO.get_purchase(op_id))["_raw_delivery_rollback"])
        stale_row = {
            "op_id": op_id,
            "guild_id": GUILD,
            "user_id": USER,
            "item_id": 7730,
            "item_name": name,
            "currency": "balance",
            "amount": 100,
            "stock_reserved": 0,
            "charged": 1,
            "refunded": 1,
            "stock_returned": 0,
            "status": TO.PURCHASE_REFUNDED,
            "detail": None,
            "history_id": None,
            "delivery_rollback": json.dumps({
                "guild_id": GUILD,
                "user_id": USER,
                "item_id": 7730,
                "item_name": name,
                "internal_type": "role",
                "role_id": rid,
                "role_added": True,
                "inventory_rolled_back": False,
                "equip_reconciled": False,
                "role_reconciled": False,
            }),
        }
        stale_row["_raw_delivery_rollback"] = stale_row["delivery_rollback"]
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        real_gp = TO.get_purchase
        calls = {"n": 0}

        async def _stale_once(oid):
            calls["n"] += 1
            if calls["n"] == 1:
                return dict(stale_row)
            return await real_gp(oid)

        TO.get_purchase = _stale_once
        try:
            res = await TO.compensate_late_delivery(
                op_id, dict(json.loads(stale_row["delivery_rollback"])), bot=bot)
        finally:
            TO.get_purchase = real_gp

        self.assertFalse(res["complete"], str(res))
        self.assertIn("absent", str(res.get("error") or "").lower(), str(res))
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=?"
                 " AND item_name=?", (GUILD, USER, name)),
            [(1,)],
            "inventory was mutated without a durable rollback descriptor")
        self.assertIsNone(
            (await TO.get_purchase(op_id))["_raw_delivery_rollback"],
            "a rollback descriptor was fabricated from a stale specification")

    async def test_p13_role_lookup_only_confirms_deletion_on_unknown_role(self):
        """P13: `_resolve_guild_role` reports a deleted role only for Unknown Role
        (`10011`) or a successful `fetch_roles` that omits it — never for Unknown
        Guild, cache misses, permissions, rate limits, timeouts or transport errors."""
        import asyncio
        import discord

        async def _resolve(guild):
            return await TO._resolve_guild_role(guild, 96040)

        role = role_stub(96040, "P13Role")

        # 1) cache hit
        guild = SimpleNamespace(get_role=lambda rid: role)
        self.assertEqual(await _resolve(guild), (role, False, None))

        # 2) cache miss, no HTTP confirmation available
        guild = SimpleNamespace(get_role=lambda rid: None)
        obj, deleted, err = await _resolve(guild)
        self.assertIsNone(obj)
        self.assertFalse(deleted)
        self.assertIsNone(err)

        # 3) fetch_role returns the role
        async def _fetch_ok(rid):
            return role
        guild = SimpleNamespace(get_role=lambda rid: None, fetch_role=_fetch_ok)
        self.assertEqual(await _resolve(guild), (role, False, None))

        # 4) Unknown Role 10011 confirms deletion
        not_found_10011 = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"),
            {"code": 10011, "message": "Unknown Role"})
        self.assertTrue(TO._is_role_not_found(not_found_10011))

        async def _fetch_unknown_role(rid):
            raise not_found_10011
        guild = SimpleNamespace(get_role=lambda rid: None,
                                fetch_role=_fetch_unknown_role)
        self.assertEqual(await _resolve(guild), (None, True, None))

        # 5) Unknown Guild 10004 does NOT confirm deletion
        not_found_10004 = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"),
            {"code": 10004, "message": "Unknown Guild"})
        self.assertFalse(TO._is_role_not_found(not_found_10004))

        async def _fetch_unknown_guild(rid):
            raise not_found_10004
        guild = SimpleNamespace(get_role=lambda rid: None,
                                fetch_role=_fetch_unknown_guild)
        obj, deleted, err = await _resolve(guild)
        self.assertFalse(deleted)
        self.assertTrue(err)

        # 6) Forbidden / rate limited / server error / timeout / transport error
        transient = [
            discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"),
                              "Missing Permissions"),
            discord.HTTPException(
                SimpleNamespace(status=429, reason="Too Many Requests"),
                "You are being rate limited"),
            discord.HTTPException(
                SimpleNamespace(status=500, reason="Internal Server Error"),
                "server error"),
            asyncio.TimeoutError(),
            OSError("transport error"),
        ]
        for exc in transient:
            async def _raise(rid, _exc=exc):
                raise _exc
            guild = SimpleNamespace(get_role=lambda rid: None, fetch_role=_raise)
            obj, deleted, err = await _resolve(guild)
            self.assertFalse(deleted, f"{type(exc).__name__} must not confirm deletion")
            self.assertTrue(err, f"{type(exc).__name__} must be reported as a lookup error")

        # 7) fetch_roles succeeding while omitting the role confirms deletion
        async def _fetch_roles_without(rid=None):
            return [role_stub(96041, "Other")]
        guild = SimpleNamespace(get_role=lambda rid: None,
                                fetch_roles=_fetch_roles_without)
        self.assertEqual(await _resolve(guild), (None, True, None))

        # 8) fetch_roles including the role resolves it
        async def _fetch_roles_with():
            return [role]
        guild = SimpleNamespace(get_role=lambda rid: None,
                                fetch_roles=_fetch_roles_with)
        self.assertEqual(await _resolve(guild), (role, False, None))

        # 9) Missing fetch methods after a cache miss never imply deletion
        guild = SimpleNamespace(get_role=lambda rid: None)
        obj, deleted, err = await _resolve(guild)
        self.assertFalse(deleted)


    async def test_p14_delivered_or_missing_operation_is_never_compensated(self):
        """P14 (characterization): compensation must never undo delivered goods and
        must never fabricate success for an operation row that does not exist."""
        name = "P14DeliveredItem"
        from utils.inventory import give_item
        await give_item(GUILD, USER, name, 1, item_type="potion", source="shop")
        delivered = rows(
            "SELECT id, quantity, item_type, source, metadata, created_at, updated_at "
            "FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name=?",
            (GUILD, USER, name))[0]
        op_id = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=7740, item_name=name,
            currency="balance", amount=100)
        await TO.update_purchase(op_id, status=TO.PURCHASE_DELIVERED, charged=1)
        spec = {
            "guild_id": GUILD,
            "user_id": USER,
            "item_id": 7740,
            "item_name": name,
            "internal_type": "potion",
            "prior_inventory": None,
            "delivered_inventory": list(delivered),
            "inventory_rolled_back": False,
            "equip_reconciled": False,
            "role_reconciled": False,
        }
        res = await TO.compensate_late_delivery(op_id, dict(spec))
        self.assertFalse(res["complete"], str(res))
        self.assertIn("delivered", str(res.get("error") or "").lower(), str(res))
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=?"
                 " AND item_name=?", (GUILD, USER, name)),
            [(1,)],
            "compensation mutated inventory for a delivered operation")
        self.assertIsNone(
            (await TO.get_purchase(op_id))["_raw_delivery_rollback"],
            "compensation fabricated a descriptor for a delivered operation")

        # Missing operation row: explicit failure, never a fabricated success.
        missing = await TO.compensate_late_delivery("no-such-op-id", dict(spec))
        self.assertFalse(missing["complete"], str(missing))
        self.assertIn("not found", str(missing.get("error") or "").lower(), str(missing))
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=?"
                 " AND item_name=?", (GUILD, USER, name)),
            [(1,)])


    # ── P15–P18: findings from the independent review ────────────────────

    async def test_p15_completion_landing_between_check_and_write_wins(self):
        """Regression P15: completion that lands after the stale invocation's
        completion check must survive its descriptor write.

        The write is refused by the SQL guard on `update_purchase`, the stale
        invocation re-reads durable state and reports completion, and it leaves
        no retry marker or inventory/role side effect behind.
        """
        rid = 98001
        role = role_stub(rid, "P15RaceColor")
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        guild.get_role = lambda r: role if int(r) == rid else None
        person.remove_roles = AsyncMock(side_effect=RuntimeError("Discord 503"))

        from utils.inventory import give_item
        name = "P15RaceColor"
        await give_item(GUILD, USER, name, 1, item_type="role", source="shop")
        await give_item(GUILD, USER, name, 2, item_type="role", source="level_claim")

        op_id = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=7801, item_name=name,
            currency="balance", amount=100)
        await TO.update_purchase(op_id, status=TO.PURCHASE_REFUNDED, refunded=1)
        stale_spec = {
            "guild_id": GUILD,
            "user_id": USER,
            "item_id": 7801,
            "item_name": name,
            "internal_type": "role",
            "role_id": rid,
            "role_added": True,
            "inventory_rolled_back": True,
            "equip_reconciled": True,
            "role_reconciled": False,
        }
        await TO.record_pending_delivery_rollback(op_id, stale_spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        self.assertNotEqual(
            (await TO.get_purchase(op_id))["_raw_delivery_rollback"], "")

        real_update = TO.update_purchase
        raced = {"done": False, "blocked": 0}

        async def _racing_update(oid, **kwargs):
            # A competing invocation finishes the rollback exactly between the
            # stale invocation's completion check and its descriptor write.
            if not raced["done"] and kwargs.get("delivery_rollback") not in (None, ""):
                raced["done"] = True
                await real_update(oid, delivery_rollback="")
            res = await real_update(oid, **kwargs)
            if not res and kwargs.get("delivery_rollback") not in (None, ""):
                raced["blocked"] += 1
            return res

        TO.update_purchase = _racing_update
        try:
            res = await TO.compensate_late_delivery(op_id, dict(stale_spec), bot=bot)
        finally:
            TO.update_purchase = real_update

        self.assertTrue(raced["done"], "the probe never staged the completion")
        self.assertGreaterEqual(
            raced["blocked"], 1,
            "the guard never refused the stale descriptor write")
        self.assertTrue(res["complete"], str(res))
        self.assertTrue(res["durable_persisted"], str(res))
        self.assertIsNone(res.get("error"), str(res))

        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op_id,)),
            [("",)],
            "a stale invocation resurrected a completed descriptor")
        self.assertEqual(
            rows("SELECT id FROM timed_holdings WHERE source='shop_late_rollback'"),
            [],
            "a stale invocation left a retry marker for finished work")
        self.assertNotIn(op_id, TO._PENDING_DELIVERY_ROLLBACKS)
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=?"
                 " AND item_name=?", (GUILD, USER, name)),
            [(3,)],
            "the stale invocation performed an inventory side effect")
        self.assertIn(role, person.roles,
                      "the stale invocation removed the Discord role")

    async def test_p16_handoff_persistence_status_is_recorded_both_paths(self):
        """Regression P16: both `handoff_to_holdings` paths must mark a failed or
        zero-row descriptor write as non-durable, clear the flag after a
        successful write, and never label a completed operation recoverable."""
        rid = 98010
        role = role_stub(rid, "P16HandoffColor")
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        guild.get_role = lambda r: role if int(r) == rid else None
        person.remove_roles = AsyncMock()

        real_update = TO.update_purchase

        def _fail_writes():
            async def _failing(oid, **kwargs):
                if kwargs.get("delivery_rollback") not in (None, ""):
                    raise RuntimeError("simulated disk error")
                return await real_update(oid, **kwargs)
            return _failing

        def _zero_row_writes():
            async def _zero(oid, **kwargs):
                if kwargs.get("delivery_rollback") not in (None, ""):
                    return False
                return await real_update(oid, **kwargs)
            return _zero

        async def _role_op():
            op = await TO.open_purchase(
                guild_id=GUILD, user_id=USER, item_id=7802,
                item_name="P16HandoffColor", currency="balance", amount=100)
            await TO.update_purchase(op, status=TO.PURCHASE_REFUNDED, refunded=1)
            spec = {
                "guild_id": GUILD, "user_id": USER, "item_id": 7802,
                "item_name": "P16HandoffColor", "internal_type": "role",
                "role_id": rid, "role_added": True,
                "delivered_inventory": self._role_snapshot(rid),
                "inventory_rolled_back": True, "equip_reconciled": True,
                "role_reconciled": False,
            }
            await TO.record_pending_delivery_rollback(op, spec, bot=bot)
            TO._PENDING_DELIVERY_ROLLBACKS.clear()
            return op, spec

        async def _holding_op():
            op = await TO.open_purchase(
                guild_id=GUILD, user_id=USER, item_id=7803,
                item_name="P16HandoffHolding", currency="balance", amount=100)
            await TO.update_purchase(op, status=TO.PURCHASE_REFUNDED, refunded=1)
            holding_id = await TO.grant_timed_holding(
                GUILD, USER, "P16HandoffHolding",
                expires_at=iso_in(5), role_id=rid, source="shop", op_id=op)
            spec = {
                "guild_id": GUILD, "user_id": USER, "item_id": 7803,
                "item_name": "P16HandoffHolding", "internal_type": "temp_role",
                "role_id": rid, "role_added": True,
                "entry_key": f"h:{holding_id}",
                "inventory_rolled_back": False, "equip_reconciled": False,
                "role_reconciled": False,
            }
            await TO.record_pending_delivery_rollback(op, spec, bot=bot)
            TO._PENDING_DELIVERY_ROLLBACKS.clear()
            return op, spec

        # ── A) raising write, permanent-role handoff ──
        op, spec = await _role_op()
        TO.update_purchase = _fail_writes()
        try:
            res = await TO.compensate_late_delivery(
                op, dict(spec), bot=bot, handoff_to_holdings=True)
        finally:
            TO.update_purchase = real_update
        self.assertTrue(res.get("handed_off"), str(res))
        self.assertFalse(res["durable_persisted"], str(res))
        mem = TO._PENDING_DELIVERY_ROLLBACKS.get(op)
        self.assertIsNotNone(mem, "the handoff dropped the in-memory retry state")
        self.assertTrue(mem.get("_durable_unpersisted"),
                        "a failed handoff write was not marked non-durable")

        # ── B) zero-row write, permanent-role handoff ──
        op, spec = await _role_op()
        TO.update_purchase = _zero_row_writes()
        try:
            res = await TO.compensate_late_delivery(
                op, dict(spec), bot=bot, handoff_to_holdings=True)
        finally:
            TO.update_purchase = real_update
        self.assertFalse(res["durable_persisted"], str(res))
        mem = TO._PENDING_DELIVERY_ROLLBACKS.get(op)
        self.assertTrue(
            mem and mem.get("_durable_unpersisted"),
            "a zero-row handoff write was not marked non-durable")

        # ── C) successful retry clears the flag ──
        res = await TO.compensate_late_delivery(
            op, dict(spec), bot=bot, handoff_to_holdings=True)
        self.assertTrue(res.get("handed_off"), str(res))
        self.assertTrue(res["durable_persisted"], str(res))
        mem = TO._PENDING_DELIVERY_ROLLBACKS.get(op)
        self.assertTrue(mem, str(res))
        self.assertFalse(
            mem.get("_durable_unpersisted"),
            "a confirmed durable handoff write left the non-durable marker set")

        # ── D) timed-holding handoff, raising write ──
        op_h, spec_h = await _holding_op()
        TO.update_purchase = _fail_writes()
        try:
            res_h = await TO.compensate_late_delivery(
                op_h, dict(spec_h), bot=bot, handoff_to_holdings=True)
        finally:
            TO.update_purchase = real_update
        self.assertTrue(res_h.get("handed_off"), str(res_h))
        self.assertFalse(res_h["durable_persisted"], str(res_h))
        mem_h = TO._PENDING_DELIVERY_ROLLBACKS.get(op_h)
        self.assertIsNotNone(mem_h, str(res_h))
        self.assertTrue(mem_h.get("_durable_unpersisted"),
                        "the timed-holding handoff did not mark its write failure")

        # ── E) completion racing the handoff write: not recoverable pending work ──
        op_r, spec_r = await _role_op()
        raced = {"done": False}

        async def _racing(oid, **kwargs):
            if not raced["done"] and kwargs.get("delivery_rollback") not in (None, ""):
                raced["done"] = True
                await real_update(oid, delivery_rollback="")
            return await real_update(oid, **kwargs)

        TO.update_purchase = _racing
        try:
            res_r = await TO.compensate_late_delivery(
                op_r, dict(spec_r), bot=bot, handoff_to_holdings=True)
        finally:
            TO.update_purchase = real_update
        self.assertTrue(res_r["complete"], str(res_r))
        self.assertNotIn(op_r, TO._PENDING_DELIVERY_ROLLBACKS,
                         "a completed handoff race left recoverable pending state")
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op_r,)),
            [("",)],
            "the handoff race overwrote the completion sentinel")
        self.assertEqual(
            [r for r in rows(
                "SELECT metadata FROM timed_holdings WHERE source='shop_late_rollback'")
             if op_r in (r[0] or "")],
            [],
            "the handoff race left an orphan retry marker for the completed operation")

    async def test_p17_repeated_failures_do_not_starve_later_markers(self):
        """Regression P17: with more permanently failing markers than the pass
        limit, later markers must still be attempted while the failures keep
        their retry state. This is marker-set fairness, distinct from the
        ordinary-expiry starvation covered by P9."""
        rid = 98020
        role = role_stub(rid, "P17FailRole")
        itx, person, bot, guild = purchase_ctx()
        guild.get_role = lambda r: role if int(r) == rid else None
        person.roles.append(role)
        person.remove_roles = AsyncMock(side_effect=RuntimeError("Discord 503"))

        failing_ops = []
        for idx in range(3):
            op = await TO.open_purchase(
                guild_id=GUILD, user_id=USER, item_id=7810 + idx,
                item_name=f"P17Fail{idx}", currency="balance", amount=100)
            await TO.update_purchase(op, status=TO.PURCHASE_REFUNDED, refunded=1)
            await TO.record_pending_delivery_rollback(op, {
                "guild_id": GUILD, "user_id": USER, "item_id": 7810 + idx,
                "item_name": f"P17Fail{idx}", "internal_type": "role",
                "role_id": rid, "role_added": True,
                "delivered_inventory": self._role_snapshot(rid),
                "inventory_rolled_back": True, "equip_reconciled": True,
                "role_reconciled": False,
            }, bot=bot)
            failing_ops.append(op)

        # A non-actionable row that used to consume a slot of the limited window.
        decoy = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=7819,
            item_name="P17Decoy", currency="balance", amount=100)
        execute(
            "UPDATE shop_purchase_operations SET delivery_rollback=? WHERE op_id=?",
            (json.dumps({"guild_id": GUILD, "user_id": USER,
                         "item_name": "P17Decoy"}), decoy))

        # The later, resolvable marker.
        good = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=7820,
            item_name="P17Good", currency="balance", amount=100)
        await TO.update_purchase(
            good, status=TO.PURCHASE_REFUNDED, refunded=1,
            delivery_rollback=json.dumps({
                "guild_id": GUILD, "user_id": USER, "item_id": 7820,
                "item_name": "P17Good", "internal_type": "role",
                "role_id": None, "role_added": False,
                "inventory_rolled_back": True, "equip_reconciled": True,
                "role_reconciled": False}))
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        # 4 candidates, limit=2: three passes guarantee every one a turn.
        for _ in range(3):
            await TO.reconcile_delivery_rollbacks(bot=bot, limit=2)

        self.assertEqual(
            (await TO.get_purchase(good))["_raw_delivery_rollback"], "",
            "the later marker was never attempted across repeated limited passes")
        # The failing markers keep their durable retry state and their rows.
        for op in failing_ops:
            raw = (await TO.get_purchase(op))["_raw_delivery_rollback"]
            self.assertNotEqual(
                raw, "", f"a failing marker lost its durable retry state: {op}")
        self.assertEqual(
            len(rows("SELECT id FROM timed_holdings WHERE source='shop_late_rollback'")),
            3,
            "failing markers did not retain exactly one retry marker each")

    async def test_p18_xp_boost_fallback_only_removes_the_shop_boost(self):
        """Regression P18: when `boost_id` is unavailable the fallback must still
        identify the purchased boost by provenance, in both insertion orders."""
        exp = "2099-01-01T00:00:00+00:00"

        async def _run(order, include_source):
            execute("DELETE FROM leveling_active_boosts")
            TO._PENDING_DELIVERY_ROLLBACKS.clear()
            op = await TO.open_purchase(
                guild_id=GUILD, user_id=USER, item_id=7830,
                item_name="P18Boost", currency="balance", amount=100)
            # The shop row carries the operation that created it, as the real
            # grant path writes it; the level-claim row is independent.
            seq = (("shop", "level_claim:77") if order == "shop_first"
                   else ("level_claim:77", "shop"))
            for src in seq:
                execute(
                    "INSERT INTO leveling_active_boosts"
                    " (guild_id, user_id, multiplier, expires_at, source,"
                    " origin_op_id) VALUES (?,?,2.0,?,?,?)",
                    (GUILD, USER, exp, src,
                     str(op) if src == "shop" else None))
            await TO.update_purchase(op, status=TO.PURCHASE_REFUNDED, refunded=1)
            spec = {
                "guild_id": GUILD, "user_id": USER, "item_id": 7830,
                "item_name": "P18Boost", "internal_type": "xp_boost",
                "boost_id": None, "boost_expires_at": exp,
                "inventory_rolled_back": False, "equip_reconciled": False,
                "role_reconciled": False,
            }
            if include_source:
                spec["boost_source"] = "shop"
            await TO.record_pending_delivery_rollback(op, spec, bot=None)
            res = await TO.compensate_late_delivery(op, dict(spec))
            remaining = [r[1] for r in rows(
                "SELECT id, source FROM leveling_active_boosts ORDER BY id")]
            label = f"order={order}, boost_source_recorded={include_source}"
            self.assertNotIn("shop", remaining,
                             f"the purchased boost was not rolled back ({label})")
            self.assertTrue(
                any(s.startswith("level_claim") for s in remaining),
                f"the independent level_claim boost was deleted ({label}): {remaining}")
            self.assertTrue(res["complete"], str(res))

        for order in ("shop_first", "claim_first"):
            for include_source in (False, True):
                await _run(order, include_source)

    # ── P19–P26: final corrective pass (stale progress, malformed rows,
    #    durable retry fairness, exact boost identity) ────────────────────

    @staticmethod
    def _role_snapshot(role_id, quantity=1):
        """The `delivered_inventory` tuple `give_reward()` returns for a role.

        The role delivery path always writes the granted role into the
        inventory row's metadata (`{"role_id": ...}`, see `give_reward`) and
        hands that row back to the shop, so every producer-generated
        descriptor carries this snapshot — including on a retry, where the row
        itself may already have been rolled back. A hand-built descriptor
        without it describes a state the shop cannot produce.
        """
        return [1, quantity, "role", "shop",
                json.dumps({"role_id": int(role_id), "expires_at": None}),
                "2026-01-01 00:00:00", "2026-01-01 00:00:00"]

    async def _refunded_op(self, name, item_id, *, internal_type="potion",
                           role_id=None, extra=None, flags=None):
        op = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=item_id, item_name=name,
            currency="balance", amount=100)
        await TO.update_purchase(op, status=TO.PURCHASE_REFUNDED, refunded=1)
        spec = {
            "guild_id": GUILD, "user_id": USER, "item_id": item_id,
            "item_name": name, "internal_type": internal_type,
            "role_id": role_id, "role_added": role_id is not None,
            "inventory_rolled_back": False, "equip_reconciled": False,
            "role_reconciled": False,
        }
        if role_id is not None and not (extra or {}).get("delivered_inventory"):
            spec["delivered_inventory"] = self._role_snapshot(role_id)
        if extra:
            spec.update(extra)
        if flags:
            spec.update(flags)
        return op, spec

    async def test_p19_stale_progress_cannot_overwrite_newer_durable_progress(self):
        """P19 (Blocker 1): a stale caller whose own branch fails must not lower
        newer durable progress written by another invocation.

        Reproduces the reviewed sequence with ONE late-delivered unit and TWO
        legitimate independent units (qty 3, rollback owed = 1):

          B compensates the late unit, its final clear fails (crash window)
            -> qty 2, descriptor flags all True
          A resumes from a stale snapshot whose `BEGIN IMMEDIATE` fails
            -> must NOT write the all-False descriptor back
          restart-equivalent reconciliation must therefore NOT decrement again
            -> qty stays 2
        """
        from utils.inventory import give_item
        name = "P19StalePotion"
        # Two independent units, then the late-delivered unit WITH its
        # purchase grant (the only thing the rollback may take back by).
        await give_item(GUILD, USER, name, 2, item_type="potion", source="shop")
        op, stale_spec = await self._refunded_op(name, 9901)
        delivered_snapshot = await late_deliver_unit(op, name)
        stale_spec["delivered_inventory"] = list(delivered_snapshot)
        await TO.record_pending_delivery_rollback(op, stale_spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        def _qty():
            return rows(
                "SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=?"
                " AND item_name=?", (GUILD, USER, name))

        def _raw():
            return rows(
                "SELECT delivery_rollback FROM shop_purchase_operations"
                " WHERE op_id=?", (op,))[0][0]

        def _flags():
            spec = json.loads(_raw())
            return tuple(bool(spec.get(f)) for f in
                         ("inventory_rolled_back", "equip_reconciled",
                          "role_reconciled"))

        self.assertEqual(_qty(), [(3,)])
        stale_op_row = await TO.get_purchase(op)

        # ── B: rollback lands, the completion sentinel write fails ──
        real_update = TO.update_purchase

        async def _clear_fails(oid, **kwargs):
            if kwargs.get("delivery_rollback") == "":
                raise RuntimeError("simulated crash before the completion sentinel")
            return await real_update(oid, **kwargs)

        TO.update_purchase = _clear_fails
        try:
            res_b = await TO.compensate_late_delivery(op, dict(stale_spec))
        finally:
            TO.update_purchase = real_update
        self.assertFalse(res_b["complete"], str(res_b))
        self.assertIn("clear", str(res_b.get("error") or "").lower(), str(res_b))
        self.assertEqual(_qty(), [(2,)], "B must roll back exactly one late unit")
        self.assertEqual(_flags(), (True, True, True),
                         f"B's progress was not durable: {_raw()!r}")

        # ── A: stale snapshot (read before B) + BEGIN IMMEDIATE fails ──
        # Emulate a *separate process*: it shares no in-memory retry cache.
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        stale_row = dict(stale_op_row)
        stale_row["delivery_rollback"] = json.dumps(stale_spec)
        stale_row["_raw_delivery_rollback"] = json.dumps(stale_spec)
        real_get_purchase = TO.get_purchase
        calls = {"n": 0}

        async def _stale_once(oid):
            calls["n"] += 1
            if calls["n"] == 1:
                return dict(stale_row)
            return await real_get_purchase(oid)

        import aiosqlite as _aiosqlite
        real_connect = _aiosqlite.connect

        class _LockedConn:
            """Connection whose `BEGIN IMMEDIATE` fails like a locked database."""

            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, attr):
                return getattr(self._conn, attr)

            async def execute(self, sql, *args, **kwargs):
                if str(sql).strip().upper().startswith("BEGIN IMMEDIATE"):
                    raise TO.aiosqlite.OperationalError("database is locked")
                return await self._conn.execute(sql, *args, **kwargs)

            async def __aenter__(self):
                await self._conn.__aenter__()
                return self

            async def __aexit__(self, *exc):
                return await self._conn.__aexit__(*exc)

        def _connect(*args, **kwargs):
            return _LockedConn(real_connect(*args, **kwargs))

        TO.get_purchase = _stale_once
        try:
            with patch.object(TO.aiosqlite, "connect", _connect):
                res_a = await TO.compensate_late_delivery(op, dict(stale_spec))
        finally:
            TO.get_purchase = real_get_purchase
        self.assertFalse(res_a["complete"], str(res_a))
        self.assertIn("locked", str(res_a.get("error") or "").lower(), str(res_a))
        self.assertEqual(_qty(), [(2,)], "the stale caller mutated inventory")
        self.assertEqual(
            _flags(), (True, True, True),
            f"a stale descriptor regressed newer durable progress: {_raw()!r}")

        # ── Cold restart + one reconciliation pass ──
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        TO._ROLLBACK_SCAN_ATTEMPTS.clear()
        stats = await TO.reconcile_delivery_rollbacks(bot=None, limit=10)
        self.assertEqual(stats["completed"], 1, str(stats))
        self.assertEqual(stats["errors"], [], str(stats))
        self.assertEqual(
            _qty(), [(2,)],
            "reconciliation destroyed a legitimate inventory unit")
        self.assertEqual(_raw(), "", "completed work left the descriptor pending")

    async def test_p20_every_descriptor_writer_keeps_newer_progress(self):
        """P20 (Blocker 1): the other two writers — `record_pending_delivery_rollback`
        and the `handoff_to_holdings` writer — must also be monotonic, and an
        initial creation from SQL NULL must still work."""
        # ── A) initial creation from SQL NULL ──
        from utils.inventory import give_item
        name = "P20Potion"
        await give_item(GUILD, USER, name, 2, item_type="potion", source="shop")
        op, spec = await self._refunded_op(name, 9920)
        self.assertIsNone(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0])
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        created = await TO.record_pending_delivery_rollback(op, spec, bot=None)
        self.assertTrue(created, "initial descriptor creation from NULL broke")
        self.assertTrue(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0])

        # ── B) a stale all-False spec must not lower True flags ──
        progressed = dict(spec)
        progressed.update({"inventory_rolled_back": True,
                           "equip_reconciled": True,
                           "retry_entry_key": "h:424242"})
        self.assertTrue(await TO.update_purchase(
            op, delivery_rollback=json.dumps(progressed)))
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        stale = dict(spec)
        stale["retry_entry_key"] = None
        wrote = await TO.record_pending_delivery_rollback(op, stale, bot=None)
        self.assertTrue(wrote, "the write was not durably persisted")
        raw_after = json.loads(rows(
            "SELECT delivery_rollback FROM shop_purchase_operations WHERE op_id=?",
            (op,))[0][0])
        self.assertTrue(raw_after.get("inventory_rolled_back"),
                        f"record_pending_delivery_rollback regressed progress: {raw_after}")
        self.assertTrue(raw_after.get("equip_reconciled"),
                        f"record_pending_delivery_rollback regressed progress: {raw_after}")
        self.assertEqual(
            raw_after.get("retry_entry_key"), "h:424242",
            "a stale spec erased the recorded retry identity")

        # ── C) handoff writer racing a newer durable write ──
        rid = 9930
        role = role_stub(rid, "P20HandoffColor")
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        guild.get_role = lambda r: role if int(r) == rid else None
        person.remove_roles = AsyncMock()
        op_h, spec_h = await self._refunded_op(
            "P20HandoffColor", 9921, internal_type="role", role_id=rid,
            flags={"inventory_rolled_back": True, "equip_reconciled": True})
        await TO.record_pending_delivery_rollback(op_h, spec_h, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        newer = dict(spec_h)
        newer.update({"inventory_rolled_back": True, "equip_reconciled": True,
                      "role_reconciled": True})
        raced = {"done": False}

        async def _newer_write_wins(oid, **kwargs):
            if not raced["done"] and kwargs.get("delivery_rollback") not in (None, ""):
                raced["done"] = True
                # Another process durably finishes the role half first.
                await real_update(oid, delivery_rollback=json.dumps(newer))
            return await real_update(oid, **kwargs)

        real_update = TO.update_purchase
        TO.update_purchase = _newer_write_wins
        try:
            res_h = await TO.compensate_late_delivery(
                op_h, dict(spec_h), bot=bot, handoff_to_holdings=True)
        finally:
            TO.update_purchase = real_update
        self.assertTrue(raced["done"], "the probe never staged the newer write")
        self.assertTrue(res_h.get("handed_off"), str(res_h))
        self.assertTrue(res_h["durable_persisted"], str(res_h))
        raw_h = json.loads(rows(
            "SELECT delivery_rollback FROM shop_purchase_operations WHERE op_id=?",
            (op_h,))[0][0])
        self.assertTrue(
            raw_h.get("role_reconciled"),
            f"the handoff writer regressed newer durable progress: {raw_h}")
        self.assertTrue(raw_h.get("inventory_rolled_back"), str(raw_h))

    async def test_p21_malformed_descriptors_are_reported_and_never_completed(self):
        """P21 (Blocker 2): `{}`, missing identity, wrong types and unknown branch
        data must be reported as errors — never as completion, never a leaked
        KeyError, and never an inventory mutation. The raw value and
        `updated_at` must be left untouched for diagnosis."""
        from utils.inventory import give_item
        name = "P21Potion"
        await give_item(GUILD, USER, name, 2, item_type="potion", source="shop")
        cases = [
            ("{}", "empty object"),
            (json.dumps({"inventory_rolled_back": False}), "guild_id"),
            (json.dumps({"guild_id": "not-a-guild", "user_id": USER,
                         "item_name": name, "internal_type": "potion"}),
             "guild_id"),
            (json.dumps({"guild_id": GUILD, "user_id": USER,
                         "item_name": name, "internal_type": "potion",
                         "inventory_rolled_back": "yes"}), "progress flag"),
            (json.dumps({"guild_id": GUILD, "user_id": USER,
                         "item_name": name, "internal_type": "wat"}), "internal_type"),
            (json.dumps({"guild_id": GUILD, "user_id": USER,
                         "item_name": name, "internal_type": "xp_boost"}),
             "boost identity"),
            ("{not-valid-json", "malformed"),
        ]
        for idx, (raw_value, expected) in enumerate(cases):
            op, _spec = await self._refunded_op(f"P21Potion{idx}", 9931 + idx)
            execute("UPDATE shop_purchase_operations SET delivery_rollback=?"
                    " WHERE op_id=?", (raw_value, op))
            before = rows(
                "SELECT delivery_rollback, updated_at FROM shop_purchase_operations"
                " WHERE op_id=?", (op,))[0]
            TO._PENDING_DELIVERY_ROLLBACKS.clear()
            res = await TO.compensate_late_delivery(op, None)
            self.assertFalse(res["complete"], f"case {raw_value!r}: {res}")
            self.assertFalse(res["durable_persisted"], str(res))
            self.assertIn(expected, str(res.get("error") or "").lower(),
                          f"case {raw_value!r}: {res}")
            after = rows(
                "SELECT delivery_rollback, updated_at FROM shop_purchase_operations"
                " WHERE op_id=?", (op,))[0]
            self.assertEqual(after[0], before[0],
                             f"case {raw_value!r}: descriptor was mutated")
            self.assertEqual(after[1], before[1],
                             f"case {raw_value!r}: a malformed row was touched")
            self.assertEqual(
                rows("SELECT quantity FROM inventory_items WHERE guild_id=?"
                     " AND user_id=? AND item_name=?", (GUILD, USER, name)),
                [(2,)], f"case {raw_value!r}: inventory was mutated")

    async def test_p22_one_malformed_row_does_not_abort_the_batch(self):
        """P22 (Blocker 2): a malformed candidate is reported and later
        independent candidates are still processed in the same pass."""
        bad, _ = await self._refunded_op("P22Bad", 9940)
        execute("UPDATE shop_purchase_operations SET delivery_rollback=?,"
                " updated_at='2000-01-01 00:00:00' WHERE op_id=?",
                (json.dumps({"inventory_rolled_back": False}), bad))
        from utils.inventory import give_item
        await give_item(GUILD, USER, "P22Good", 1, item_type="potion", source="shop")
        p22_snapshot = rows(
            "SELECT id, quantity, item_type, source, metadata, created_at,"
            " updated_at FROM inventory_items WHERE item_name='P22Good'")[0]
        good, good_spec = await self._refunded_op(
            "P22Good", 9941, extra={"delivered_inventory": list(p22_snapshot)})
        good_spec.update({"inventory_rolled_back": True,
                          "equip_reconciled": True, "role_reconciled": True})
        await TO.record_pending_delivery_rollback(good, good_spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        TO._ROLLBACK_SCAN_ATTEMPTS.clear()

        stats = await TO.reconcile_delivery_rollbacks(bot=None, limit=10)
        self.assertEqual(stats["completed"], 1, str(stats))
        self.assertEqual(len(stats["errors"]), 1, str(stats))
        self.assertIn(bad, stats["errors"][0], str(stats))
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (good,))[0][0], "",
            "the valid candidate after the malformed one was never processed")
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (bad,))[0][0],
            json.dumps({"inventory_rolled_back": False}),
            "the malformed descriptor was destroyed instead of preserved")

    async def test_p23_restarts_cannot_starve_later_candidates(self):
        """P23 (Blocker 3): durable retry fairness. Two permanently failing
        (malformed) rows must stop consuming the limited window after a restart,
        so a later valid candidate is eventually processed. `updated_at` is never
        repurposed; the durable attempt counter drives the rotation."""
        corrupt = []
        for idx in range(2):
            op, _ = await self._refunded_op(f"P23Corrupt{idx}", 9950 + idx)
            execute("UPDATE shop_purchase_operations SET delivery_rollback=?,"
                    " updated_at='2000-01-01 00:00:0%d' WHERE op_id=?" % idx,
                    ("{corrupt-%d" % idx, op))
            corrupt.append(op)
        from utils.inventory import give_item
        await give_item(GUILD, USER, "P23Good", 1, item_type="potion", source="shop")
        p23_snapshot = rows(
            "SELECT id, quantity, item_type, source, metadata, created_at,"
            " updated_at FROM inventory_items WHERE item_name='P23Good'")[0]
        good, good_spec = await self._refunded_op(
            "P23Good", 9959, extra={"delivered_inventory": list(p23_snapshot)})
        good_spec.update({"inventory_rolled_back": True,
                          "equip_reconciled": True, "role_reconciled": True})
        await TO.record_pending_delivery_rollback(good, good_spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        before_updated = {op: rows(
            "SELECT updated_at FROM shop_purchase_operations WHERE op_id=?",
            (op,))[0][0] for op in corrupt}

        raw_good = None
        passes = 0
        for passes in range(1, 4):
            TO._ROLLBACK_SCAN_ATTEMPTS.clear()   # simulate a process restart
            await TO.reconcile_delivery_rollbacks(bot=None, limit=2)
            raw_good = rows(
                "SELECT delivery_rollback FROM shop_purchase_operations"
                " WHERE op_id=?", (good,))[0][0]
            if raw_good == "":
                break
        self.assertEqual(
            raw_good, "",
            f"the valid candidate was starved across {passes} restarts")
        self.assertLessEqual(passes, 2,
                             "durable attempt rotation took too many passes")
        for idx, op in enumerate(corrupt):
            self.assertEqual(
                rows("SELECT delivery_rollback FROM shop_purchase_operations"
                     " WHERE op_id=?", (op,))[0][0],
                "{corrupt-%d" % idx,
                "a fail-closed row lost its state (or was falsely completed)")
            self.assertEqual(
                rows("SELECT updated_at FROM shop_purchase_operations"
                     " WHERE op_id=?", (op,))[0][0],
                before_updated[op],
                "`updated_at` was repurposed for retry fairness")
            attempts = rows(
                "SELECT delivery_rollback_attempts FROM shop_purchase_operations"
                " WHERE op_id=?", (op,))[0][0]
            self.assertGreater(
                int(attempts or 0), 0,
                "the durable attempt counter never advanced for a failing row")

    async def test_p24_unresolvable_descriptor_keeps_its_retry_marker(self):
        """P24 (Blocker 2): cleanup must not retire a late-rollback marker merely
        because no usable specification can be resolved for it."""
        rid = 9960
        role = role_stub(rid, "P24Role")
        _, person, bot, _ = purchase_ctx(granted_role=role)
        person.roles.append(role)
        op, _ = await self._refunded_op("P24Holding", 9961,
                                        internal_type="role", role_id=rid)
        execute("UPDATE shop_purchase_operations SET delivery_rollback=?"
                " WHERE op_id=?", (json.dumps({"inventory_rolled_back": False}), op))
        holding_id = await TO.grant_timed_holding(
            GUILD, USER, "P24Holding", expires_at=iso_in(-2), role_id=rid,
            source="shop_late_rollback")
        entry_key = f"h:{holding_id}"
        execute("UPDATE timed_holdings SET metadata=? WHERE id=?",
                (json.dumps({"op_id": op, "late_rollback": True}), holding_id))

        self.assertFalse(
            await TO._late_rollback_prereqs_complete(op),
            "an unusable descriptor was accepted as rollback-complete")
        self.assertFalse(
            await TO._late_rollback_prereqs_complete(None, entry_key=entry_key),
            "an unusable descriptor let the marker be retired")
        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats["removed"], 0, str(stats))
        self.assertEqual(
            rows("SELECT id FROM timed_holdings WHERE id=?", (holding_id,)),
            [(holding_id,)],
            "the retry marker was retired without resolving its descriptor")
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0],
            json.dumps({"inventory_rolled_back": False}),
            "cleanup mutated the malformed descriptor")

    async def test_p25_ambiguous_boost_identity_fails_closed(self):
        """P25 (Secondary): with two same-source/same-expiry boosts and no
        recorded `boost_id`, compensation must remove neither row and report the
        ambiguity instead of deleting another grant's boost.

        Two variants, because they are now different failures:
        * both rows record THIS operation (a duplicated grant) — ambiguous;
        * neither records it (legacy / non-Shop rows) — unprovable.
        Both must fail closed and keep every row.
        """
        exp = "2099-02-02T00:00:00+00:00"
        for label, owned in (("both rows owned by this operation", True),
                             ("no row records this operation", False)):
            execute("DELETE FROM leveling_active_boosts")
            op, spec = await self._refunded_op(
                "P25Boost", 9970, internal_type="xp_boost",
                extra={"boost_id": None, "boost_expires_at": exp,
                       "boost_source": "shop"})
            for multiplier in (2.0, 3.0):
                execute(
                    "INSERT INTO leveling_active_boosts"
                    " (guild_id,user_id,multiplier,expires_at,source,origin_op_id)"
                    " VALUES (?,?,?,?,'shop',?)",
                    (GUILD, USER, multiplier, exp,
                     str(op) if owned else None))
            ids = [r[0] for r in rows(
                "SELECT id FROM leveling_active_boosts ORDER BY id")]
            await TO.record_pending_delivery_rollback(op, spec, bot=None)
            res = await TO.compensate_late_delivery(op, dict(spec))
            self.assertFalse(res["complete"], f"{label}: {res}")
            expected = "ambiguous" if owned else "unprovable"
            self.assertIn(expected, str(res.get("error") or "").lower(),
                          f"{label}: {res}")
            self.assertEqual(
                [r[0] for r in rows(
                    "SELECT id FROM leveling_active_boosts ORDER BY id")], ids,
                f"{label}: compensation deleted a boost it could not identify")
            self.assertNotEqual(
                rows("SELECT delivery_rollback FROM shop_purchase_operations"
                     " WHERE op_id=?", (op,))[0][0], "",
                f"{label}: the un-identified boost rollback was recorded as "
                f"finished")

    async def test_p26_boost_grant_reports_and_removes_only_its_own_row(self):
        """P26 (Secondary): the shop grant path records the exact inserted row id
        (`lastrowid`), so a rollback removes only the purchased boost even when a
        second shop boost shares the same `source` AND `expires_at`."""
        from cogs.shop import _deliver_purchase
        from utils.xp_calculator import grant_xp_boost

        execute("DELETE FROM leveling_active_boosts")
        itx = SimpleNamespace(client=None)
        op, spec = await self._refunded_op(
            "P26Boost", 9971, internal_type="xp_boost")
        boost_op = op
        delivery = await _deliver_purchase(
            itx, guild_id=GUILD, user_id=USER, itype="xp_boost",
            listing_type="xp_boost", name="P26Boost", multiplier=2.0,
            duration_hours=24, source="shop", op_id=str(boost_op))
        self.assertTrue(delivery["success"], str(delivery))
        boost_id = delivery.get("boost_id")
        self.assertIsNotNone(
            boost_id, f"the delivery recorded no exact boost id: {delivery}")

        purchased = rows(
            "SELECT id, expires_at, multiplier FROM leveling_active_boosts"
            " WHERE id=?", (int(boost_id),))
        self.assertEqual(len(purchased), 1)
        self.assertEqual(purchased[0][2], 2.0)
        self.assertEqual(purchased[0][1], delivery["boost_expires_at"])

        # A second shop boost with the SAME source and the SAME expiry string:
        # `(source, expires_at)` can no longer identify the purchase.
        decoy_id = execute(
            "INSERT INTO leveling_active_boosts"
            " (guild_id,user_id,multiplier,expires_at,source)"
            " VALUES (?,?,5.0,?,'shop')",
            (GUILD, USER, purchased[0][1]))
        self.assertNotEqual(decoy_id, int(boost_id))

        spec.update({"boost_id": int(boost_id),
                     "boost_expires_at": delivery["boost_expires_at"],
                     "boost_source": "shop"})
        self.assertEqual(
            rows("SELECT origin_op_id FROM leveling_active_boosts WHERE id=?",
                 (int(boost_id),)), [(str(boost_op),)],
            "the delivery did not record the operation that created the boost")
        await TO.record_pending_delivery_rollback(op, spec, bot=None)
        res = await TO.compensate_late_delivery(op, dict(spec))
        self.assertTrue(res["complete"], str(res))
        remaining = [r[0] for r in rows(
            "SELECT id FROM leveling_active_boosts ORDER BY id")]
        self.assertEqual(
            remaining, [decoy_id],
            "the rollback removed the wrong same-source/same-expiry boost")

        # The public string-returning contract is unchanged for other callers.
        self.assertIsInstance(await grant_xp_boost(GUILD, USER, 2.0, 1), str)


    # ── P27–P30: required identity per rollback branch ────────────────────
    # `cogs/shop.py::process_purchase` always records the real producer shape:
    # a timed role carries `entry_key="h:<timed_holdings.id>"` (returned by
    # `grant_timed_product`), a permanent role carries the `role_id` it added
    # (`role_added` from `give_reward`). A descriptor that does not identify the
    # thing the branch must undo can never be treated as rolled back.

    async def _timed_role_setup(self, rid, op=None):
        """A delivered timed role: live holding, member holding the role, op refunded.

        The holding is created with `op_id=op`, exactly as
        `cogs/shop.py::_deliver_purchase` creates it, so the rollback can prove
        the key belongs to this operation instead of merely the same member.
        """
        purge_timed()
        role = role_stub(rid, f"P27Role{rid}")
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        holding_id = await TO.grant_timed_holding(
            GUILD, USER, f"P27Holding{rid}", expires_at=iso_in(5), role_id=rid,
            source="shop", op_id=op)
        entry_key = f"h:{holding_id}"
        return role, person, bot, holding_id, entry_key

    async def test_p27_timed_role_without_usable_holding_key_never_completes(self):
        """P27 (confirmed defect): a `temp_role` descriptor whose `entry_key`
        does not identify its live holding must stay pending — on 48d7e51 it
        skipped every branch, hit the generic success path, cleared the
        descriptor and left the holding and Discord role in place."""
        rid = 9975
        for label, bad_key in (
            ("missing", "__absent__"),
            ("null", None),
            ("not-a-key", "not-a-key"),
            ("malformed-h", "h:abc"),
            ("no-such-holding", "h:999999"),
        ):
            op, spec = await self._refunded_op(
                f"P27Role{rid}", 9972, internal_type="temp_role", role_id=rid)
            role, person, bot, holding_id, real_key = await self._timed_role_setup(
                rid, op=op)
            spec["entry_key"] = real_key
            if bad_key == "__absent__":
                spec.pop("entry_key", None)
            else:
                spec["entry_key"] = bad_key
            await TO.record_pending_delivery_rollback(op, spec, bot=bot)
            TO._PENDING_DELIVERY_ROLLBACKS.clear()
            before = rows("SELECT expires_at FROM timed_holdings WHERE id=?",
                          (holding_id,))

            res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)

            self.assertFalse(res["complete"], f"{label}: {res}")
            self.assertTrue(res.get("error"), f"{label}: no diagnostic: {res}")
            self.assertIn("holding", str(res["error"]).lower(), f"{label}: {res}")
            self.assertEqual(
                rows("SELECT expires_at FROM timed_holdings WHERE id=?",
                     (holding_id,)),
                before,
                f"{label}: the holding was mutated without a verifiable key")
            self.assertIn(role, person.roles, f"{label}: the role was silently kept")
            self.assertEqual(person.remove_roles.await_count, 0, label)
            durable = rows(
                "SELECT delivery_rollback FROM shop_purchase_operations"
                " WHERE op_id=?", (op,))[0][0]
            self.assertNotEqual(durable, "", f"{label}: descriptor was cleared")
            self.assertEqual(json.loads(durable)["role_reconciled"], False, label)

        # The clean pass must not retire it either: nothing can be resolved for
        # its marker because its descriptor is unusable.
        stats = await TO.reconcile_delivery_rollbacks(bot=bot, limit=10)
        self.assertEqual(stats.get("completed", 0), 0, str(stats))

        # Control: the real producer shape (a live `h:<id>` key owned by this
        # operation) compensates.
        op, spec = await self._refunded_op(
            f"P27Role{rid}", 9973, internal_type="temp_role", role_id=rid)
        role, person, bot, holding_id, real_key = await self._timed_role_setup(
            rid, op=op)
        spec["entry_key"] = real_key
        await TO.record_pending_delivery_rollback(op, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)
        self.assertTrue(res["complete"], str(res))
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "",
            "the valid descriptor never reached the durable completion sentinel")
        self.assertEqual(
            rows("SELECT id FROM timed_holdings WHERE id=?", (holding_id,)), [],
            "the holding of a compensated timed role was not retired")
        self.assertEqual(person.remove_roles.await_count, 1)
        self.assertNotIn(role, person.roles)

    async def test_p28_key_of_another_members_holding_is_never_retired(self):
        """P28: a corrupted descriptor must not delete another member's holding."""
        role, person, bot, holding_id, real_key = await self._timed_role_setup(9982)
        other_user = USER + 1
        seed_member(user=other_user)
        other_holding = await TO.grant_timed_holding(
            GUILD, other_user, "P28OtherColor", expires_at=iso_in(50),
            role_id=9981, source="shop")
        foreign_key = f"h:{other_holding}"
        self.assertNotEqual(foreign_key, real_key)
        op, spec = await self._refunded_op(
            "P28Role", 9974, internal_type="temp_role", role_id=9982,
            extra={"entry_key": foreign_key})
        await TO.record_pending_delivery_rollback(op, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        foreign_before = rows(
            "SELECT id, guild_id, user_id, expires_at FROM timed_holdings"
            " WHERE id=?", (other_holding,))

        res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("does not belong", str(res.get("error", "")))
        self.assertEqual(
            rows("SELECT id, guild_id, user_id, expires_at FROM timed_holdings"
                 " WHERE id=?", (other_holding,)),
            foreign_before,
            "another member's holding was expired by a corrupted key")
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0] != "", True)

    async def test_p29_permanent_role_without_role_id_is_not_reconciled(self):
        """P29: `role_added` defaults to True, so a permanent-role descriptor
        without `role_id` cannot prove the granted role was removed. The one
        legitimate alternative form is an explicit `role_added=False` (the
        member already held the role and nothing was added)."""
        rid = 9985
        role = role_stub(rid, "P29Role")
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        op, spec = await self._refunded_op(
            "P29Role", 9975, internal_type="role", role_id=None,
            extra={"role_added": True})
        await TO.record_pending_delivery_rollback(op, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("role_id", str(res.get("error", "")))
        self.assertIn(role, person.roles, "role left behind was silently accepted")
        durable = rows(
            "SELECT delivery_rollback FROM shop_purchase_operations"
            " WHERE op_id=?", (op,))[0][0]
        self.assertNotEqual(durable, "")
        self.assertEqual(json.loads(durable)["role_reconciled"], False)

        # Explicit `role_added=False`: nothing was added to Discord, but the
        # permanent role is still delivered as an inventory row, so the
        # descriptor carries that row's snapshot exactly as the shop writes it.
        op2, spec2 = await self._refunded_op(
            "P29AlreadyHeld", 9976, internal_type="role", role_id=None,
            extra={"role_added": False,
                   "delivered_inventory": self._role_snapshot(9985)})
        await TO.record_pending_delivery_rollback(op2, spec2, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        res2 = await TO.compensate_late_delivery(op2, dict(spec2), bot=bot)
        self.assertTrue(res2["complete"], str(res2))
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op2,))[0][0], "")

    async def test_p30_unhandled_internal_type_never_claims_completion(self):
        """P30: the terminal fallback in `compensate_late_delivery` must not mark
        an unknown branch rolled back (on 48d7e51 it set all three flags True).

        Nothing the validator accepts reaches that fallback today, so the branch
        is exercised directly with the validator accepting a future type — the
        guard matters when a new `internal_type` is validated before its
        compensation branch exists.
        """
        _, _, bot, _ = purchase_ctx()
        op, spec = await self._refunded_op(
            "P30Future", 9977, internal_type="wat")
        await TO.record_pending_delivery_rollback(op, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        # The validator itself refuses the unknown type (so would any writer).
        ok, problem = TO._validate_delivery_rollback_spec(dict(spec))
        self.assertFalse(ok)
        self.assertIn("unknown internal_type", problem)
        res0 = await TO.compensate_late_delivery(op, dict(spec), bot=bot)
        self.assertFalse(res0["complete"], str(res0))

        real_validate = TO._validate_delivery_rollback_spec

        def _accept_future(candidate):
            if candidate.get("internal_type") == "wat":
                return True, None
            return real_validate(candidate)

        from unittest.mock import patch
        with patch.object(TO, "_validate_delivery_rollback_spec", _accept_future):
            res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("No delivery_rollback branch", str(res.get("error", "")))
        durable = json.loads(rows(
            "SELECT delivery_rollback FROM shop_purchase_operations"
            " WHERE op_id=?", (op,))[0][0])
        self.assertNotEqual(durable, "")
        self.assertFalse(durable["inventory_rolled_back"])
        self.assertFalse(durable["equip_reconciled"])
        self.assertFalse(durable["role_reconciled"])


    async def test_p31_timed_role_without_role_id_is_not_reconciled(self):
        """P31: the holding can be expired, but without `role_id` the Discord
        role cannot be removed — the descriptor must stay pending (on 48d7e51 it
        was marked `role_reconciled=True` and cleared, keeping the role)."""
        rid = 9988
        op, spec = await self._refunded_op(
            f"P31Role{rid}", 9978, internal_type="temp_role", role_id=None,
            extra={"role_added": True})
        role, person, bot, holding_id, real_key = await self._timed_role_setup(
            rid, op=op)
        spec["entry_key"] = real_key
        # The producer always rewrites role_id from the listing; simulate the
        # damaged shape (identity lost) while the holding key is still valid.
        spec["role_id"] = None
        await TO.record_pending_delivery_rollback(op, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("role_id", str(res.get("error", "")))
        self.assertIn(role, person.roles, "the granted role was silently retained")
        self.assertEqual(person.remove_roles.await_count, 0)
        durable = json.loads(rows(
            "SELECT delivery_rollback FROM shop_purchase_operations"
            " WHERE op_id=?", (op,))[0][0])
        self.assertFalse(durable["role_reconciled"])


    # ── P32–P33: stackable/timed rollbacks need real provenance ───────────
    # `cogs/shop.py::_deliver_purchase` delivers a timed Item as a holding
    # (`entry_key="h:<id>"`, no inventory snapshot) and a stackable grant with
    # the `delivered_inventory` snapshot `give_reward()` returned. A descriptor
    # missing BOTH cannot identify what this purchase delivered.

    async def test_p32_timed_item_without_holding_key_never_guesses(self):
        """P32: a timed Item whose `h:` key was lost must not fall into the
        stackable branch — on 83f097f it deleted an independently granted
        same-named unit, left the holding live and reported completion."""
        for label, bad_key in (("missing", "__absent__"), ("null", None),
                               ("not-a-key", "not-a-key")):
            await reset_database()
            seed_member()
            purge_timed()
            op, spec = await self._refunded_op(
                "Rental Badge", 9979, internal_type="shop_custom")
            holding_id = await TO.grant_timed_holding(
                GUILD, USER, "Rental Badge",
                expires_at="2099-01-01T00:00:00+00:00",
                item_type="shop_custom", source="shop", op_id=op)
            # An INDEPENDENT grant of the same item name (e.g. a level claim).
            from utils.inventory import give_item
            await give_item(GUILD, USER, "Rental Badge", 1,
                            item_type="shop_custom", source="level_claim")
            spec["entry_key"] = f"h:{holding_id}"
            if bad_key == "__absent__":
                spec.pop("entry_key", None)
            else:
                spec["entry_key"] = bad_key
            await TO.record_pending_delivery_rollback(op, spec, bot=None)
            TO._PENDING_DELIVERY_ROLLBACKS.clear()

            res = await TO.compensate_late_delivery(op, dict(spec), bot=None)

            self.assertFalse(res["complete"], f"{label}: {res}")
            self.assertIn("delivered-inventory snapshot", str(res.get("error")),
                          f"{label}: {res}")
            self.assertEqual(
                rows("SELECT quantity FROM inventory_items"
                     " WHERE item_name='Rental Badge' AND source='level_claim'"),
                [(1,)],
                f"{label}: the independently granted unit was destroyed")
            self.assertEqual(
                rows("SELECT id FROM timed_holdings WHERE id=?", (holding_id,)),
                [(holding_id,)],
                f"{label}: the holding was retired without a verifiable key")
            self.assertNotEqual(
                rows("SELECT delivery_rollback FROM shop_purchase_operations"
                     " WHERE op_id=?", (op,))[0][0], "",
                f"{label}: descriptor was cleared")

        # Control: the real producer shape (holding key) still rolls back.
        await reset_database(); seed_member(); purge_timed()
        op, spec = await self._refunded_op(
            "Rental Badge", 9980, internal_type="shop_custom")
        holding_id = await TO.grant_timed_holding(
            GUILD, USER, "Rental Badge", expires_at="2099-01-01T00:00:00+00:00",
            item_type="shop_custom", source="shop", op_id=op)
        spec["entry_key"] = f"h:{holding_id}"
        await TO.record_pending_delivery_rollback(op, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        res = await TO.compensate_late_delivery(op, dict(spec), bot=None)
        self.assertTrue(res["complete"], str(res))
        self.assertEqual(rows("SELECT id FROM timed_holdings WHERE id=?",
                              (holding_id,)), [])

    async def test_p33_stackable_rollback_requires_delivered_snapshot(self):
        """P33: a stackable descriptor with no `delivered_inventory` snapshot
        must not remove a same-named unit that was granted independently — on
        83f097f it deleted the unit and reported completion."""
        from utils.inventory import give_item
        await reset_database(); seed_member(); purge_timed()
        await give_item(GUILD, USER, "Golden Key", 1, item_type="shop_custom",
                        source="level_claim")
        op, spec = await self._refunded_op(
            "Golden Key", 9981, internal_type="shop_custom")
        await TO.record_pending_delivery_rollback(op, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        res = await TO.compensate_late_delivery(op, dict(spec), bot=None)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("delivered-inventory snapshot", str(res.get("error")))
        self.assertEqual(
            rows("SELECT item_name, quantity, source FROM inventory_items"),
            [("Golden Key", 1, "level_claim")],
            "the independent unit was removed by a snapshot-less rollback")
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "")

        # Control: with the real delivered snapshot the shop's unit is removed
        # and the independent unit survives.
        await reset_database(); seed_member(); purge_timed()
        await give_item(GUILD, USER, "Golden Key", 1, item_type="shop_custom",
                        source="level_claim")
        before_snap = rows(
            "SELECT id,quantity,item_type,source,metadata,created_at,updated_at"
            " FROM inventory_items WHERE item_name='Golden Key'")[0]
        op2, spec2 = await self._refunded_op(
            "Golden Key", 9982, internal_type="shop_custom")
        after_snap = await late_deliver_unit(op2, "Golden Key",
                                             item_type="shop_custom")
        spec2["prior_inventory"] = list(before_snap)
        spec2["delivered_inventory"] = list(after_snap)
        await TO.record_pending_delivery_rollback(op2, spec2, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        res2 = await TO.compensate_late_delivery(op2, dict(spec2), bot=None)
        self.assertTrue(res2["complete"], str(res2))
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE item_name='Golden Key'"),
            [(1,)], "the independent unit did not survive a correct rollback")
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op2,))[0][0], "")

    # ── P34–P39: a holding belongs to an OPERATION, not just to a member ──
    # One member can hold the same timed product twice (two purchases). Member,
    # item name and product id are then identical, so only the operation
    # recorded on the holding at creation (`origin_op_id`) — or, for legacy
    # rows, the operation's own journal entry naming that exact key — binds it.
    # P34/P35/P39 are written in the legacy shape so the defect is demonstrable
    # on the PREVIOUS code; P36/P37 exercise the `origin_op_id` binding.

    def _holding_row(self, entry_key):
        return rows(
            "SELECT id, expires_at, metadata FROM timed_holdings WHERE id=?",
            (int(str(entry_key).split(":", 1)[1]),))

    async def _legacy_two_holdings(self, sid, rid=None):
        """Two holdings for the SAME member, granted without an origin marker.

        This is the shape every holding written before `origin_op_id` existed
        has, and the only evidence available for it is the operation journal.
        """
        purge_timed()
        person = bot = role = None
        if rid is not None:
            role = role_stub(rid, f"P34Color{rid}")
            itx, person, bot, guild = purchase_ctx(granted_role=role)
            person.roles.append(role)
            guild.get_role = lambda r: role if int(r) == rid else None
        name = f"P34Color{rid}" if rid is not None else f"P35Rental{sid}"
        expire = iso_in(24)
        own = await TO.grant_timed_holding(
            GUILD, USER, name, expires_at=expire, item_type="shop_custom",
            source="shop", role_id=rid)
        other = await TO.grant_timed_holding(
            GUILD, USER, name, expires_at=expire, item_type="shop_custom",
            source="shop", role_id=rid)
        if rid is not None:
            from utils.equip_engine import record_equipped
            await record_equipped(GUILD, USER, name, role_id=rid,
                                  entry_key=f"h:{other}")
        return own, other, person, bot, role, name

    async def test_p34_other_operations_holding_is_never_retired(self):
        """P34 (confirmed defect): a descriptor pointing at ANOTHER operation's
        holding of the same member must not expire, delete or unequip it, and
        must not complete.

        On 130c6dc the member-only ownership check passed: the other purchase's
        holding was expired and deleted, the equipped slot was re-pointed to this
        operation's holding, and the descriptor was cleared as compensated.
        """
        rid = 9931
        own, other, person, bot, role, name = await self._legacy_two_holdings(
            1, rid=rid)
        own_key, target_key = f"h:{own}", f"h:{other}"
        before_target = self._holding_row(target_key)
        before_own = self._holding_row(own_key)
        before_equipped = rows(
            "SELECT item_name, role_id, entry_key FROM equipped_roles"
            " WHERE guild_id=? AND user_id=?", (GUILD, USER))
        self.assertEqual(before_equipped, [(name, rid, target_key)],
                         "fixture: the second purchase must own the equipped slot")
        removes_before = person.remove_roles.await_count

        op, spec = await self._refunded_op(
            name, 8801, internal_type="temp_role", role_id=rid)
        # The operation's OWN journal records the holding it really created.
        await TO.update_purchase(op, detail=f"holding {own_key}")
        # The descriptor is corrupted to point at the other purchase's holding.
        spec["entry_key"] = target_key
        await TO.record_pending_delivery_rollback(op, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)

        self.assertFalse(res["complete"], str(res))
        self.assertEqual(self._holding_row(target_key), before_target,
                         "another operation's holding was expired or stamped")
        self.assertEqual(self._holding_row(own_key), before_own,
                         "this operation's own holding was touched")
        self.assertEqual(
            rows("SELECT item_name, role_id, entry_key FROM equipped_roles"
                 " WHERE guild_id=? AND user_id=?", (GUILD, USER)),
            before_equipped, "the equipped slot of the other holding was changed")
        self.assertEqual(person.remove_roles.await_count, removes_before,
                         "a Discord role was removed for a foreign holding")
        self.assertIn(role, person.roles)
        durable = rows("SELECT delivery_rollback FROM shop_purchase_operations"
                       " WHERE op_id=?", (op,))[0][0]
        self.assertNotEqual(durable, "", "the descriptor was cleared")
        durable_spec = json.loads(durable)
        self.assertFalse(durable_spec["inventory_rolled_back"])
        self.assertFalse(durable_spec["role_reconciled"])
        # The ordinary 10-minute sweep must not retire it either.
        stats = await TO.cleanup_expired_holdings(bot)
        self.assertEqual(stats.get("removed", 0), 0, str(stats))
        self.assertEqual(self._holding_row(target_key), before_target)

    async def test_p35_other_operations_timed_item_is_never_deleted(self):
        """P35: the same gap for a timed Item, whose `internal_type` is a
        stackable one — Branch 1 runs before the stackable fallback, so nothing
        else stops the deletion. On 130c6dc it completed and deleted the other
        purchase's holding."""
        own, other, _person, _bot, _role, name = await self._legacy_two_holdings(2)
        own_key, target_key = f"h:{own}", f"h:{other}"
        before_target = self._holding_row(target_key)

        op, spec = await self._refunded_op(name, 8802, internal_type="shop_custom")
        await TO.update_purchase(op, detail=f"holding {own_key}")
        spec["entry_key"] = target_key
        spec["role_added"] = False
        await TO.record_pending_delivery_rollback(op, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        res = await TO.compensate_late_delivery(op, dict(spec), bot=None)

        self.assertFalse(res["complete"], str(res))
        self.assertEqual(self._holding_row(target_key), before_target,
                         "the other operation's timed item was expired or deleted")
        self.assertEqual(len(self._holding_row(own_key)), 1,
                         "this operation's own holding was touched")
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "",
            "the descriptor was cleared without compensating anything")

    async def _marked_two_holdings(self, rid):
        """Two timed Colours, each recording the operation that created it."""
        purge_timed()
        role = role_stub(rid, f"P36Color{rid}")
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        guild.get_role = lambda r: role if int(r) == rid else None
        op_a = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=8805,
            item_name=f"P36Color{rid}", currency="balance", amount=250)
        await TO.update_purchase(op_a, status=TO.PURCHASE_REFUNDED, refunded=1)
        a = await TO.grant_timed_product(
            bot, GUILD, USER, item_name=f"P36Color{rid}", duration_hours=24,
            item_type="temp_role", category="color", product_id=8805,
            role_id=rid, source="shop", op_id=op_a,
            reason=f"Shop purchase: P36Color{rid}")
        person.add_roles = AsyncMock()
        op_b = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=8805,
            item_name=f"P36Color{rid}", currency="balance", amount=250)
        await TO.update_purchase(op_b, status=TO.PURCHASE_DELIVERED, charged=1)
        b = await TO.grant_timed_product(
            bot, GUILD, USER, item_name=f"P36Color{rid}", duration_hours=24,
            item_type="temp_role", category="color", product_id=8805,
            role_id=rid, source="shop", op_id=op_b,
            reason=f"Shop purchase: P36Color{rid}")
        return op_a, op_b, a["entry_key"], b["entry_key"], person, bot, role

    async def test_p36_origin_marker_that_names_another_operation_is_refused(self):
        """P36: the creation-time `origin_op_id` marker identifies the purchase.
        A descriptor carrying the other operation's marked holding is refused
        without touching either holding."""
        rid = 9936
        op_a, op_b, own_key, target_key, person, bot, role = await self._marked_two_holdings(rid)
        self.assertEqual(
            (await TO.timed_holding_provenance(target_key))["origin_op_id"],
            str(op_b), "fixture: the target must record the other operation")
        before_target = self._holding_row(target_key)
        before_equipped = rows(
            "SELECT item_name, role_id, entry_key FROM equipped_roles"
            " WHERE guild_id=? AND user_id=?", (GUILD, USER))
        spec = {
            "guild_id": GUILD, "user_id": USER, "item_id": 8805,
            "item_name": f"P36Color{rid}", "internal_type": "temp_role",
            "role_id": rid, "role_added": True, "entry_key": target_key,
            "inventory_rolled_back": False, "equip_reconciled": False,
            "role_reconciled": False,
        }
        await TO.record_pending_delivery_rollback(op_a, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        res = await TO.compensate_late_delivery(op_a, dict(spec), bot=bot)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("another operation", str(res.get("error", "")), str(res))
        self.assertEqual(self._holding_row(target_key), before_target)
        self.assertEqual(len(self._holding_row(own_key)), 1)
        self.assertEqual(
            rows("SELECT item_name, role_id, entry_key FROM equipped_roles"
                 " WHERE guild_id=? AND user_id=?", (GUILD, USER)),
            before_equipped)
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op_a,))[0][0], "")

    async def test_p37_verified_operation_still_compensates_only_its_own(self):
        """P37 (control): when the holding records THIS operation, the rollback
        completes, retires only its own holding and leaves the other purchase
        (holding and equipped slot) untouched."""
        rid = 9937
        op_a, op_b, own_key, target_key, person, bot, role = await self._marked_two_holdings(rid)
        before_equipped = rows(
            "SELECT item_name, role_id, entry_key FROM equipped_roles"
            " WHERE guild_id=? AND user_id=?", (GUILD, USER))
        spec = {
            "guild_id": GUILD, "user_id": USER, "item_id": 8805,
            "item_name": f"P36Color{rid}", "internal_type": "temp_role",
            "role_id": rid, "role_added": True, "entry_key": own_key,
            "inventory_rolled_back": False, "equip_reconciled": False,
            "role_reconciled": False,
        }
        await TO.record_pending_delivery_rollback(op_a, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        res = await TO.compensate_late_delivery(op_a, dict(spec), bot=bot)

        self.assertTrue(res["complete"], str(res))
        self.assertEqual(self._holding_row(own_key), [],
                         "this operation's own holding was not retired")
        self.assertEqual(len(self._holding_row(target_key)), 1,
                         "the other operation's holding was retired")
        self.assertEqual(
            rows("SELECT item_name, role_id, entry_key FROM equipped_roles"
                 " WHERE guild_id=? AND user_id=?", (GUILD, USER)),
            before_equipped, "the other purchase's equipped slot was disturbed")
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op_a,))[0][0], "",
            "a verified rollback never reached the durable completion sentinel")

    async def test_p38_journal_detail_is_not_accepted_as_holding_provenance(self):
        """P38 (F3, corrected): a journal `detail` naming the key is NOT proof.

        This test previously wrote `detail='holding h:<id>'` onto a refunded
        operation by hand and treated it as reachable legacy evidence. It is not
        reachable: that detail is written only by the `pending -> delivered`
        transition (`claim_purchase_transition`), and a `delivered` operation is
        refused by `compensate_late_delivery`, so an operation that is actually
        compensated never carries it. A holding with no recorded origin operation
        therefore cannot be tied to this purchase and must be kept.
        """
        own, other, _person, _bot, _role, name = await self._legacy_two_holdings(3)
        own_key = f"h:{own}"
        self.assertIsNone(
            (await TO.timed_holding_provenance(own_key))["origin_op_id"],
            "fixture: this holding must have no origin marker")
        op, spec = await self._refunded_op(name, 8803, internal_type="shop_custom")
        await TO.update_purchase(op, detail=f"holding {own_key}")
        spec["entry_key"] = own_key
        await TO.record_pending_delivery_rollback(op, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        before = rows("SELECT id, expires_at FROM timed_holdings ORDER BY id")

        res = await TO.compensate_late_delivery(op, dict(spec), bot=None)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("no originating purchase operation",
                      str(res.get("error", "")), str(res))
        self.assertEqual(rows("SELECT id, expires_at FROM timed_holdings ORDER BY id"),
                         before, "a journal detail string authorized a deletion")
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "",
            "the descriptor was cleared without provenance")

    async def test_p39_unprovable_legacy_holding_keeps_pending_descriptor(self):
        """P39 (F3): a holding with no recorded operation, and a journal detail
        that no longer names it, stays pending for operator recovery — with a
        diagnostic that says so, never a silent expiry and never a false
        'complete'. (On 130c6dc it was expired, deleted and reported complete.)"""
        own, _other, _person, _bot, _role, name = await self._legacy_two_holdings(4)
        own_key = f"h:{own}"
        op, spec = await self._refunded_op(name, 8804, internal_type="shop_custom")
        await TO.update_purchase(op, detail="Operator resolved via refund")
        spec["entry_key"] = own_key
        await TO.record_pending_delivery_rollback(op, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        before = rows("SELECT id, expires_at FROM timed_holdings ORDER BY id")

        res = await TO.compensate_late_delivery(op, dict(spec), bot=None)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("manual recovery", str(res.get("error", "")), str(res))
        self.assertEqual(rows("SELECT id, expires_at FROM timed_holdings ORDER BY id"),
                         before, "an unprovable holding was expired or deleted")
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "",
            "the descriptor was cleared without proof")
        # The supported manual-recovery path still surfaces the operation.
        self.assertTrue(
            any(r.get("op_id") == op
                for r in await TO.list_purchase_operations(status=None)),
            "the operator listing lost the pending operation")

    # ── P40–P44: cross-operation ownership (Akuroi's review) ──────────────

    async def _role_rollback_ready(self, rid, name="P40Color"):
        """A refunded permanent-role operation whose delivery added the role."""
        role = role_stub(rid, name)
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        guild.get_role = lambda r: role if int(r) == rid else None
        person.remove_roles = AsyncMock()
        op, spec = await self._refunded_op(
            name, 8810, internal_type="role", role_id=rid,
            extra={"inventory_rolled_back": True, "equip_reconciled": True})
        return op, spec, role, person, bot

    async def test_p40_other_operations_holding_is_never_retired_as_a_marker(self):
        """P40 (F1, Akuroi's case): a descriptor whose `retry_entry_key` names
        ANOTHER operation's holding must not delete it, must not strip a Discord
        role, must not change equipment and must not complete.

        On 8bc0a59 the member-only check passed: the foreign holding was deleted,
        `remove_roles` was called once and the descriptor was cleared as fully
        compensated.
        """
        rid = 9941
        for label, kind in (("a live non-marker holding", "holding"),
                            ("another operation's late-rollback marker", "marker")):
            await reset_database(); seed_member(); purge_timed()
            op_b = await TO.open_purchase(
                guild_id=GUILD, user_id=USER, item_id=8811,
                item_name="P40Live", currency="balance", amount=100)
            if kind == "holding":
                await TO.update_purchase(op_b, status=TO.PURCHASE_DELIVERED, charged=1)
                granted = await TO.grant_timed_product(
                    None, GUILD, USER, item_name="P40Live", duration_hours=24,
                    item_type="shop_custom", product_id=8811, source="shop",
                    op_id=op_b, reason="Shop purchase: P40Live")
                foreign_key = granted["entry_key"]
            else:
                await TO.update_purchase(op_b, status=TO.PURCHASE_REFUNDED, refunded=1)
                foreign_key, _created = await TO._ensure_role_retry_marker(
                    op_id=str(op_b), guild_id=GUILD, user_id=USER,
                    item_name="P40Live", role_id=rid, item_id=8811,
                    category=None)
            from utils.equip_engine import record_equipped
            await record_equipped(GUILD, USER, "P40Live", role_id=rid,
                                  entry_key=foreign_key)

            op, spec, role, person, bot = await self._role_rollback_ready(rid)
            before_holding = self._holding_row(foreign_key)
            before_equipped = rows(
                "SELECT item_name, role_id, entry_key FROM equipped_roles"
                " WHERE guild_id=? AND user_id=?", (GUILD, USER))
            spec["retry_entry_key"] = foreign_key
            await TO.record_pending_delivery_rollback(op, spec, bot=bot)
            TO._PENDING_DELIVERY_ROLLBACKS.clear()

            res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)

            self.assertFalse(res["complete"], f"{label}: {res}")
            self.assertIn("retry marker", str(res.get("error", "")).lower(),
                          f"{label}: {res}")
            self.assertEqual(self._holding_row(foreign_key), before_holding,
                             f"{label}: the foreign holding was retired")
            self.assertEqual(person.remove_roles.await_count, 0,
                             f"{label}: a Discord role was removed for a foreign marker")
            self.assertIn(role, person.roles, f"{label}: the role was stripped")
            self.assertEqual(
                rows("SELECT item_name, role_id, entry_key FROM equipped_roles"
                     " WHERE guild_id=? AND user_id=?", (GUILD, USER)),
                before_equipped, f"{label}: equipment was changed")
            self.assertNotEqual(
                rows("SELECT delivery_rollback FROM shop_purchase_operations"
                     " WHERE op_id=?", (op,))[0][0], "",
                f"{label}: the descriptor was cleared")

    async def test_p41_legitimate_retry_marker_is_still_retired(self):
        """P41 (control for F1): the operation's OWN marker is still retired, the
        role removed exactly once and the descriptor completed."""
        rid = 9942
        op, spec, role, person, bot = await self._role_rollback_ready(rid, "P41Color")
        marker_key, created = await TO._ensure_role_retry_marker(
            op_id=str(op), guild_id=GUILD, user_id=USER, item_name="P41Color",
            role_id=rid, item_id=8810, category=None)
        self.assertTrue(created)
        spec["retry_entry_key"] = marker_key
        await TO.record_pending_delivery_rollback(op, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)

        self.assertTrue(res["complete"], str(res))
        self.assertEqual(
            rows("SELECT id FROM timed_holdings WHERE id=?",
                 (int(marker_key.split(":")[1]),)), [],
            "the operation's own marker was not retired")
        self.assertEqual(person.remove_roles.await_count, 1)
        self.assertNotIn(role, person.roles)
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "")

    async def test_p42_other_operations_boost_is_never_deleted(self):
        """P42 (F2, Akuroi's case): a descriptor carrying ANOTHER operation's
        live `boost_id` must not delete that boost, and must not complete.

        On 8bc0a59 the delete was `WHERE id=? AND guild_id=? AND user_id=?`, so a
        same-member boost of a different purchase was removed and the operation
        was reported compensated.
        """
        from utils.xp_calculator import grant_xp_boost_details
        await reset_database(); seed_member(); purge_timed()
        op_b = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=8812, item_name="P42BoostB",
            currency="balance", amount=150)
        await TO.update_purchase(op_b, status=TO.PURCHASE_DELIVERED, charged=1)
        b = await grant_xp_boost_details(GUILD, USER, 2.0, 2, source="shop",
                                         op_id=str(op_b))
        claim = await grant_xp_boost_details(GUILD, USER, 1.5, 24,
                                             source="level_claim:42")
        op_a, spec = await self._refunded_op(
            "P42BoostA", 8813, internal_type="xp_boost",
            extra={"boost_id": b["boost_id"],
                   "boost_expires_at": b["expires_at"],
                   "boost_source": "shop"})
        await TO.record_pending_delivery_rollback(op_a, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        before = rows("SELECT id, source FROM leveling_active_boosts ORDER BY id")

        res = await TO.compensate_late_delivery(op_a, dict(spec), bot=None)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("another operation's boost", str(res.get("error", "")), str(res))
        self.assertEqual(
            rows("SELECT id, source FROM leveling_active_boosts ORDER BY id"),
            before, "a boost belonging to another purchase was deleted")
        self.assertIn(b["boost_id"], [r[0] for r in before])
        self.assertIn(claim["boost_id"], [r[0] for r in before])
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op_a,))[0][0], "",
            "the descriptor was cleared")

    async def test_p42b_legacy_shop_boost_of_another_purchase_is_kept(self):
        """P42b (F2, behavioural on both trees): a Shop boost written before the
        provenance column existed records no operation. If a descriptor for op A
        names op B's boost, the old code deleted it and reported completion
        (`complete=True`, B's boost gone). The fix keeps it and leaves the
        descriptor pending, so an operator decides."""
        from utils.xp_calculator import grant_xp_boost_details
        await reset_database(); seed_member(); purge_timed()
        op_b = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=8817, item_name="P42bBoostB",
            currency="balance", amount=150)
        await TO.update_purchase(op_b, status=TO.PURCHASE_DELIVERED, charged=1)
        # The pre-provenance shape: a real Shop grant with no recorded operation.
        b = await grant_xp_boost_details(GUILD, USER, 2.0, 2, source="shop")
        op_a, spec = await self._refunded_op(
            "P42bBoostA", 8818, internal_type="xp_boost",
            extra={"boost_id": b["boost_id"],
                   "boost_expires_at": b["expires_at"],
                   "boost_source": "shop"})
        await TO.record_pending_delivery_rollback(op_a, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        before = rows("SELECT id, source FROM leveling_active_boosts ORDER BY id")

        res = await TO.compensate_late_delivery(op_a, dict(spec), bot=None)

        self.assertFalse(res["complete"], str(res))
        self.assertEqual(
            rows("SELECT id, source FROM leveling_active_boosts ORDER BY id"),
            before, "another purchase's Shop boost was deleted")
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op_a,))[0][0], "",
            "the descriptor was cleared")

    async def test_p43_boost_without_recorded_operation_fails_closed(self):
        """P43 (F2): a boost written by a non-Shop producer (or before the
        provenance column existed) records no operation. A descriptor naming it
        must keep it and stay pending — deleting it could destroy a level-claim
        or potion grant."""
        from utils.xp_calculator import grant_xp_boost_details
        await reset_database(); seed_member(); purge_timed()
        legacy = await grant_xp_boost_details(GUILD, USER, 2.0, 2, source="potion")
        self.assertEqual(
            rows("SELECT origin_op_id FROM leveling_active_boosts WHERE id=?",
                 (legacy["boost_id"],)), [(None,)],
            "fixture: this boost must carry no origin operation")
        op, spec = await self._refunded_op(
            "P43Boost", 8814, internal_type="xp_boost",
            extra={"boost_id": legacy["boost_id"],
                   "boost_expires_at": legacy["expires_at"],
                   "boost_source": "potion"})
        await TO.record_pending_delivery_rollback(op, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        res = await TO.compensate_late_delivery(op, dict(spec), bot=None)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("records no originating purchase operation",
                      str(res.get("error", "")), str(res))
        self.assertEqual(
            rows("SELECT id, source FROM leveling_active_boosts"),
            [(legacy["boost_id"], "potion")], "an unprovable boost was deleted")
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "")

    async def test_p44_verified_boost_is_rolled_back_exactly(self):
        """P44 (control for F2): a boost recorded against THIS operation is
        removed, while a level-claim boost and another operation's boost of the
        same member survive."""
        from utils.xp_calculator import grant_xp_boost_details
        await reset_database(); seed_member(); purge_timed()
        op_a, spec = await self._refunded_op(
            "P44Boost", 8815, internal_type="xp_boost")
        a = await grant_xp_boost_details(GUILD, USER, 2.0, 2, source="shop",
                                         op_id=str(op_a))
        other_op = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=8816,
            item_name="P44Other", currency="balance", amount=150)
        await TO.update_purchase(other_op, status=TO.PURCHASE_DELIVERED, charged=1)
        other = await grant_xp_boost_details(GUILD, USER, 3.0, 2, source="shop",
                                             op_id=str(other_op))
        claim = await grant_xp_boost_details(GUILD, USER, 1.5, 24,
                                             source="level_claim:44")
        spec.update({"boost_id": a["boost_id"],
                     "boost_expires_at": a["expires_at"],
                     "boost_source": "shop"})
        await TO.record_pending_delivery_rollback(op_a, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        res = await TO.compensate_late_delivery(op_a, dict(spec), bot=None)

        self.assertTrue(res["complete"], str(res))
        remaining = [r[0] for r in rows(
            "SELECT id FROM leveling_active_boosts ORDER BY id")]
        self.assertNotIn(a["boost_id"], remaining,
                         "this purchase's boost was not rolled back")
        self.assertIn(other["boost_id"], remaining,
                      "another operation's boost was deleted")
        self.assertIn(claim["boost_id"], remaining,
                      "an independent level-claim boost was deleted")
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op_a,))[0][0], "")

    # ── P45–P49: descriptor identity must be reconciled with the grant ─────
    # A descriptor's own `role_id` / `item_name` is a claim, not evidence. The
    # authoritative record is the one the producer wrote at delivery time: the
    # timed holding's `role_id`, the delivered inventory row's
    # `metadata.role_id`, and that row's id (captured in the snapshot). Where a
    # hand-built descriptor disagrees, the rollback must refuse instead of
    # acting on a role or a unit this purchase never granted.

    async def test_p45_timed_role_descriptor_role_id_must_match_the_holding(self):
        """P45 (confirmed defect): a `temp_role` descriptor whose `role_id` is
        not the holding's recorded role must not remove that other role, must
        not retire the holding or its equipment, and must not complete.

        A forged descriptor naming a role the purchase never granted used to be
        passed straight to `remove_roles` while the holding and its equipped
        slot were deleted, and the operation was reported compensated.
        """
        granted, other = 7001, 7002
        op, spec = await self._refunded_op(
            "P45Color", 8817, internal_type="temp_role", role_id=granted,
            flags={"role_added": True})
        role, person, bot, holding_id, entry_key = await self._timed_role_setup(
            granted, op=op)
        other_role = role_stub(other, "P45BystanderRole")
        person.roles.append(other_role)
        # The forged role must be resolvable: on the unpatched tree the rollback
        # looked it up and handed it to `remove_roles`.
        guild = bot.get_guild(GUILD)
        guild.get_role = lambda r: (
            role if int(r) == granted
            else other_role if int(r) == other else None)
        from utils.equip_engine import record_equipped
        await record_equipped(GUILD, USER, "P45Color", role_id=granted,
                              entry_key=entry_key)
        spec["entry_key"] = entry_key
        spec["role_id"] = other          # forged / corrupted
        await TO.record_pending_delivery_rollback(op, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        before_holdings = rows("SELECT id, role_id FROM timed_holdings ORDER BY id")
        before_equipped = rows(
            "SELECT item_name, role_id, entry_key FROM equipped_roles"
            " WHERE guild_id=? AND user_id=?", (GUILD, USER))

        res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("granted role", str(res.get("error", "")), str(res))
        self.assertEqual(person.remove_roles.await_count, 0,
                         "a Discord role was removed for a role_id that nothing "
                         "ties to this purchase")
        self.assertIn(role, person.roles)
        self.assertIn(other_role, person.roles)
        self.assertEqual(rows("SELECT id, role_id FROM timed_holdings ORDER BY id"),
                         before_holdings, "the holding was retired")
        self.assertEqual(
            rows("SELECT item_name, role_id, entry_key FROM equipped_roles"
                 " WHERE guild_id=? AND user_id=?", (GUILD, USER)),
            before_equipped, "equipment was changed")
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "",
            "the descriptor was cleared without reconciling the role")

    async def test_p46_timed_role_control_removes_only_the_holding_role(self):
        """P46 (control for P45): the holding's own role is still removed once,
        its holding retired, its equipped slot cleared and the descriptor
        completed."""
        rid = 7003
        op, spec = await self._refunded_op(
            "P46Color", 8818, internal_type="temp_role", role_id=rid,
            flags={"role_added": True})
        role, person, bot, holding_id, entry_key = await self._timed_role_setup(
            rid, op=op)
        from utils.equip_engine import record_equipped
        await record_equipped(GUILD, USER, "P46Color", role_id=rid,
                              entry_key=entry_key)
        spec["entry_key"] = entry_key
        await TO.record_pending_delivery_rollback(op, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()

        res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)

        self.assertTrue(res["complete"], str(res))
        self.assertEqual(person.remove_roles.await_count, 1)
        removed = person.remove_roles.await_args[0][0]
        self.assertEqual(getattr(removed, "id", None), rid,
                         "the rollback removed a role other than the granted one")
        self.assertNotIn(role, person.roles)
        self.assertEqual(rows("SELECT id FROM timed_holdings WHERE id=?",
                              (holding_id,)), [])
        self.assertEqual(rows("SELECT item_name FROM equipped_roles"
                              " WHERE guild_id=? AND user_id=?", (GUILD, USER)), [])
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "")

    async def test_p47_permanent_role_descriptor_role_id_must_match_delivered_row(self):
        """P47 (confirmed defect): a permanent-role descriptor naming a
        different role than the one recorded in its delivered inventory row must
        not strip that other role from the member, and must not complete.

        The inventory half is still rolled back (it is identity-verified); the
        Discord/equipment half must refuse. On the unpatched tree the descriptor
        named the role handed to `remove_roles`, so the member lost a role this
        purchase never granted while keeping the refunded one.
        """
        granted, other = 7004, 7005
        name = "P47Perm"
        rid = granted
        role = role_stub(rid, name)
        itx, person, bot, guild = purchase_ctx(granted_role=role)
        person.roles.append(role)
        person.remove_roles = AsyncMock()

        from utils.inventory import set_quantity
        await set_quantity(GUILD, USER, name, 1, item_type="role", source="shop",
                           metadata={"role_id": granted, "expires_at": None})
        delivered = rows(
            "SELECT id, quantity, item_type, source, metadata, created_at,"
            " updated_at FROM inventory_items WHERE guild_id=? AND user_id=?"
            " AND item_name=?", (GUILD, USER, name))[0]
        op, spec = await self._refunded_op(
            name, 8819, internal_type="role", role_id=granted,
            extra={"delivered_inventory": list(delivered)})
        spec["role_id"] = other
        other_role = role_stub(other, "P47BystanderRole")
        person.roles.append(other_role)
        guild.get_role = lambda r: (
            role if int(r) == granted
            else other_role if int(r) == other else None)
        await TO.record_pending_delivery_rollback(op, spec, bot=bot)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        before_equipped = rows(
            "SELECT item_name, role_id, entry_key FROM equipped_roles"
            " WHERE guild_id=? AND user_id=?", (GUILD, USER))

        res = await TO.compensate_late_delivery(op, dict(spec), bot=bot)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("granted role", str(res.get("error", "")), str(res))
        self.assertEqual(person.remove_roles.await_count, 0,
                         "a Discord role was removed for a role_id that the "
                         "delivered inventory record contradicts")
        self.assertIn(role, person.roles)
        self.assertIn(other_role, person.roles)
        self.assertEqual(
            rows("SELECT item_name, role_id, entry_key FROM equipped_roles"
                 " WHERE guild_id=? AND user_id=?", (GUILD, USER)),
            before_equipped, "equipment was changed")
        durable = json.loads(rows(
            "SELECT delivery_rollback FROM shop_purchase_operations"
            " WHERE op_id=?", (op,))[0][0])
        # The role identity is now reconciled BEFORE the inventory mutation, so a
        # descriptor that cannot prove which role it granted leaves the member's
        # inventory untouched for the operator instead of rolling half of it back
        # first. Nothing was compensated, and nothing was claimed.
        self.assertFalse(durable.get("inventory_rolled_back"), str(durable))
        self.assertFalse(durable.get("role_reconciled"), str(durable))
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE guild_id=? AND"
                 " user_id=? AND item_name=?", (GUILD, USER, name)),
            [(1,)], "inventory was rolled back despite an unprovable role")

    async def test_p48_stackable_descriptor_item_name_must_match_the_snapshot(self):
        """P48 (confirmed defect): a stackable descriptor whose `item_name`
        addresses a different row than its `delivered_inventory` snapshot must
        not decrement or delete that unrelated grant, and must not complete.

        On the unpatched tree `rollback_item_inventory_grant` selected by name,
        so an unrelated three-unit claim row was decremented to two while this
        purchase's own row was left untouched.
        """
        own_name, other_name = "P48Own", "P48Other"
        from utils.inventory import give_item
        await give_item(GUILD, USER, other_name, 3, item_type="shop_custom",
                        source="level_claim")
        op, spec = await self._refunded_op(
            own_name, 8820, internal_type="shop_custom")
        delivered = await late_deliver_unit(op, own_name, item_type="shop_custom")
        spec["delivered_inventory"] = list(delivered)
        spec["item_name"] = other_name
        await TO.record_pending_delivery_rollback(op, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        before = rows("SELECT item_name, quantity, source FROM inventory_items"
                      " WHERE guild_id=? AND user_id=? ORDER BY item_name",
                      (GUILD, USER))

        res = await TO.compensate_late_delivery(op, dict(spec), bot=None)

        self.assertFalse(res["complete"], str(res))
        # The purchase grant names `own_name`; a descriptor addressing another
        # item is an identity mismatch the reversal refuses before any write.
        self.assertIn("identity_mismatch", str(res.get("error", "")), str(res))
        self.assertEqual(
            rows("SELECT item_name, quantity, source FROM inventory_items"
                 " WHERE guild_id=? AND user_id=? ORDER BY item_name",
                 (GUILD, USER)),
            before, "an unrelated grant was decremented or deleted")
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "",
            "the descriptor was cleared without identifying the grant")

    async def test_p49_delivered_snapshot_row_must_still_be_the_named_row(self):
        """P49: a snapshot whose row no longer exists, while a different row now
        carries the descriptor's `item_name`, is a conflict — not a no-op.

        Completing there would claim the delivered unit was rolled back while
        deleting/decrementing a row this purchase never created.
        """
        name = "P49Own"
        from utils.inventory import give_item
        await give_item(GUILD, USER, name, 2, item_type="shop_custom",
                        source="level_claim")
        delivered = rows(
            "SELECT id, quantity, item_type, source, metadata, created_at,"
            " updated_at FROM inventory_items WHERE guild_id=? AND user_id=?"
            " AND item_name=?", (GUILD, USER, name))[0]
        fake = list(delivered)
        fake[0] = int(delivered[0]) + 900
        op, spec = await self._refunded_op(
            name, 8821, internal_type="shop_custom",
            extra={"delivered_inventory": fake})
        await TO.record_pending_delivery_rollback(op, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        before = rows("SELECT item_name, quantity FROM inventory_items"
                      " WHERE guild_id=? AND user_id=?", (GUILD, USER))

        res = await TO.compensate_late_delivery(op, dict(spec), bot=None)

        self.assertFalse(res["complete"], str(res))
        # The forged snapshot is never consulted: the purchase has no grant,
        # so it is refused as legacy_no_provenance and nothing is touched.
        self.assertIn("legacy_no_provenance", str(res.get("error", "")), str(res))
        self.assertEqual(
            rows("SELECT item_name, quantity FROM inventory_items"
                 " WHERE guild_id=? AND user_id=?", (GUILD, USER)),
            before, "a row this purchase did not create was mutated")
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "")

    async def test_p50_conflicting_role_id_never_removes_or_completes_across_replays(self):
        """P50: a conflicting descriptor stays refused on every replay, so an
        operator must resolve it — no silent completion, and the bystander role
        is never removed even after repeated reconciliation passes.
        """
        granted, other = 7006, 7007
        op, spec = await self._refunded_op(
            "P50Color", 8822, internal_type="temp_role", role_id=granted,
            flags={"role_added": True})
        role, person, bot, holding_id, entry_key = await self._timed_role_setup(
            granted, op=op)
        bystander = role_stub(other, "P50Bystander")
        person.roles.append(bystander)
        guild = bot.get_guild(GUILD)
        guild.get_role = lambda r: (
            role if int(r) == granted
            else bystander if int(r) == other else None)
        spec["entry_key"] = entry_key
        spec["role_id"] = other
        await TO.record_pending_delivery_rollback(op, spec, bot=bot)
        for _ in range(3):
            TO._PENDING_DELIVERY_ROLLBACKS.clear()
            await TO.reconcile_delivery_rollbacks(bot=bot, limit=5)
        self.assertEqual(person.remove_roles.await_count, 0)
        self.assertIn(bystander, person.roles)
        self.assertIn(role, person.roles)
        self.assertEqual(rows("SELECT id FROM timed_holdings WHERE id=?",
                              (holding_id,)), [(holding_id,)])
        self.assertNotEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op,))[0][0], "")



# ── 12. ownership/provenance boundary (cycle 2 regressions) ─────────────────

OTHER_GUILD = GUILD + 1
OTHER_USER = USER + 1


class RollbackOwnershipBoundaryTests(unittest.IsolatedAsyncioTestCase):
    """Every rollback branch must address the operation, not the descriptor.

    Each case below was a live defect before the boundary existed: a
    self-consistent descriptor naming a foreign guild/member, a conflicting
    inventory key, missing delivered evidence or a wrong boost id could mutate
    (or report completion over) state the purchase never created.
    """

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        execute("DELETE FROM shop_purchase_operations")
        execute("DELETE FROM equipped_roles")
        execute("DELETE FROM leveling_active_boosts")

    async def _row(self, name, *, guild=GUILD, user=USER, qty=1,
                   item_type="custom", source="shop", metadata=None):
        await set_quantity(guild, user, name, qty, item_type=item_type,
                           source=source, metadata=metadata)
        return rows(
            "SELECT id, quantity, item_type, source, metadata, created_at,"
            " updated_at FROM inventory_items"
            " WHERE guild_id=? AND user_id=? AND item_name=?",
            (guild, user, name))[0]

    async def _op(self, name="BoundThing", amount=100):
        return await TO.open_purchase(
            GUILD, USER, item_id=1, item_name=name, currency="balance",
            amount=amount)

    @staticmethod
    def _spec(**overrides):
        spec = {"guild_id": GUILD, "user_id": USER, "item_id": 1,
                "item_name": "BoundThing", "internal_type": "potion",
                "inventory_rolled_back": False, "equip_reconciled": False,
                "role_reconciled": False}
        spec.update(overrides)
        return spec

    @staticmethod
    def _forged_snapshot(row_id=999999, quantity=1):
        """A snapshot row id that does not exist, shaped like the producer's."""
        return (row_id, quantity, "custom", "shop", None, None, None)

    async def _compensate(self, op_id, spec, **kwargs):
        """Arm the durable descriptor the runtime writes, then compensate.

        `compensate_late_delivery` only ever touches state on behalf of a
        persisted descriptor (that is the recovery contract), so a descriptor
        must exist first — the same order `process_purchase` uses.
        """
        await TO.record_pending_delivery_rollback(op_id, spec, bot=None)
        return await TO.compensate_late_delivery(op_id, spec, **kwargs)

    # ── A: descriptor identity vs. journal row ──────────────────────────

    async def test_a_descriptor_for_another_guild_cannot_touch_that_guild(self):
        op_id = await self._op()
        victim = await self._row("BoundThing", guild=OTHER_GUILD, qty=3)
        res = await self._compensate(
            op_id, self._spec(guild_id=OTHER_GUILD, delivered_inventory=victim))
        self.assertFalse(res["complete"], str(res))
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE id=?",
                 (victim[0],)),
            [(3,)], "a descriptor naming another guild mutated its inventory")
        stored = json.loads((await TO.get_purchase(op_id))[
            "_raw_delivery_rollback"])
        self.assertIn("not bound to this purchase", stored["last_error"])
        self.assertTrue(stored["last_error_at"])

    async def test_a_descriptor_for_another_member_cannot_touch_that_member(self):
        op_id = await self._op()
        victim = await self._row("BoundThing", user=OTHER_USER, qty=2)
        res = await self._compensate(
            op_id, self._spec(user_id=OTHER_USER, delivered_inventory=victim))
        self.assertFalse(res["complete"], str(res))
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE id=?",
                 (victim[0],)),
            [(2,)], "a descriptor naming another member mutated their inventory")

    async def test_a_descriptor_missing_its_identity_is_refused(self):
        op_id = await self._op()
        mine = await self._row("BoundThing", qty=2)
        spec = self._spec(delivered_inventory=mine)
        spec.pop("guild_id")
        res = await self._compensate(op_id, spec)
        self.assertFalse(res["complete"], str(res))
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE id=?", (mine[0],)),
            [(2,)], "an unidentifiable descriptor still mutated inventory")

    async def test_a_foreign_descriptor_is_refused_before_any_discord_lookup(self):
        """The ownership boundary must precede external calls, not follow them.

        The ordering is observed with an explicit call log rather than an
        exception side effect: production catches exceptions around the member
        lookup, so a raising stub could be swallowed and this test would pass
        without ever proving where the boundary sits.
        """
        op_id = await self._op()
        victim = await self._row("BoundThing", user=OTHER_USER, qty=1)
        role = role_stub(703, "VictimRole")
        itx, person, bot, guild = purchase_ctx(granted_role=role)

        calls = []

        def _logged(name, fn):
            def wrapper(*args, **kwargs):
                calls.append(name)
                return fn(*args, **kwargs)
            return wrapper

        async def _fetch_member(uid):
            calls.append("fetch_member")
            return person

        bot.get_guild = _logged("bot.get_guild", bot.get_guild)
        guild.get_member = _logged("guild.get_member", guild.get_member)
        guild.fetch_member = _fetch_member

        res = await self._compensate(
            op_id, self._spec(item_name="BoundThing", user_id=OTHER_USER,
                              internal_type="role", role_id=703,
                              role_added=True, entry_key="h:1",
                              delivered_inventory=victim),
            bot=bot)

        self.assertFalse(res["complete"], str(res))
        self.assertIn("not bound to this purchase", str(res["error"]))
        self.assertEqual(
            calls, [],
            "the descriptor was refused only after touching Discord lookups: "
            f"{calls}")
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE id=?",
                 (victim[0],)), [(1,)])

    async def test_a_legitimate_stackable_descriptor_still_completes(self):
        op_id = await self._op()
        mine = await late_deliver_unit(op_id, "BoundThing", item_type="custom")
        res = await self._compensate(
            op_id, self._spec(delivered_inventory=mine))
        self.assertTrue(res["complete"], str(res))
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE id=?", (mine[0],)),
            [(0,)], "the delivered unit was not rolled back")
        self.assertEqual((await TO.get_purchase(op_id))[
            "_raw_delivery_rollback"], "")

    # ── B/C: role descriptor key and evidence ───────────────────────────

    async def test_b_role_descriptor_with_foreign_entry_key_clears_no_slot(self):
        op_id = await self._op("Knight", amount=250)
        mine = await self._row("Knight", item_type="role",
                               metadata={"role_id": 702})
        unrelated = await self._row("Squire", item_type="role",
                                    metadata={"role_id": 703})
        from utils.equip_engine import record_equipped
        await record_equipped(GUILD, USER, "Squire", role_id=703,
                                 entry_key=f"i:{unrelated[0]}")
        res = await self._compensate(
            op_id, self._spec(item_name="Knight", internal_type="role",
                              role_id=702, role_added=True,
                              entry_key=f"i:{unrelated[0]}",
                              delivered_inventory=mine))
        self.assertFalse(res["complete"], str(res))
        self.assertEqual(
            rows("SELECT item_name, entry_key FROM equipped_roles"),
            [("Squire", f"i:{unrelated[0]}")],
            "a conflicting descriptor key cleared an unrelated equip slot")
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE id=?", (mine[0],)),
            [(1,)])

    async def test_c_role_descriptor_without_evidence_refuses_before_mutation(self):
        op_id = await self._op("Knight", amount=250)
        mine = await self._row("Knight", item_type="role",
                               metadata={"role_id": 702})
        res = await self._compensate(
            op_id, self._spec(item_name="Knight", internal_type="role",
                              role_id=702, role_added=True))
        self.assertFalse(res["complete"], str(res))
        self.assertEqual(
            rows("SELECT quantity FROM inventory_items WHERE id=?", (mine[0],)),
            [(1,)], "a descriptor with no evidence mutated before refusing")
        stored = json.loads((await TO.get_purchase(op_id))[
            "_raw_delivery_rollback"])
        self.assertIn("records no delivered inventory snapshot",
                      stored["last_error"])
        self.assertNotIn(
            (await TO.get_purchase(op_id))["status"],
            (TO.PURCHASE_DELIVERED, TO.PURCHASE_REFUNDED),
            "a refused rollback must not report the operation as settled")
        self.assertTrue(
            (await TO.get_purchase(op_id))["_raw_delivery_rollback"],
            "the refused descriptor must be kept for recovery")

    async def test_c_legitimate_role_descriptor_still_completes(self):
        op_id = await self._op("Knight", amount=250)
        mine = await self._row("Knight", item_type="role",
                               metadata={"role_id": 702})
        role = role_stub(702, "Knight")
        itx, person, bot, guild = purchase_ctx(granted_role=role,
                                               roles_held=[role])
        res = await self._compensate(
            op_id, self._spec(item_name="Knight", internal_type="role",
                              role_id=702, role_added=True,
                              entry_key=f"i:{mine[0]}",
                              delivered_inventory=mine),
            bot=bot)
        self.assertTrue(res["complete"], str(res))
        self.assertEqual(
            rows("SELECT COUNT(*) FROM inventory_items WHERE id=?", (mine[0],)),
            [(0,)], "the delivered role record was not rolled back")
        person.remove_roles.assert_awaited()

    # ── D: an operation cannot complete while its own boost is live ─────

    async def test_d_wrong_boost_id_cannot_complete_over_a_live_own_boost(self):
        exp = "2099-01-01T00:00:00+00:00"
        op_id = await self._op("BoundBoost", amount=300)
        execute(
            "INSERT INTO leveling_active_boosts"
            " (guild_id, user_id, multiplier, expires_at, source, origin_op_id)"
            " VALUES (?,?,2.0,?,'shop',?), (?,?,2.0,?,'level_claim',NULL)",
            (GUILD, USER, exp, str(op_id), GUILD, USER, exp))
        ids = [r[0] for r in rows(
            "SELECT id FROM leveling_active_boosts ORDER BY id")]
        independent_id = ids[1]
        res = await self._compensate(
            op_id, self._spec(item_name="BoundBoost", internal_type="xp_boost",
                              boost_id=independent_id, boost_expires_at=exp))
        self.assertFalse(res["complete"], str(res))
        remaining = rows("SELECT id, source FROM leveling_active_boosts"
                         " ORDER BY id")
        self.assertEqual(len(remaining), 2,
                         f"a refusal mutated boosts: {remaining}")

    async def test_d_own_boost_is_deleted_by_provenance_when_id_is_stale(self):
        exp = "2099-01-01T00:00:00+00:00"
        op_id = await self._op("BoundBoost", amount=300)
        execute(
            "INSERT INTO leveling_active_boosts"
            " (guild_id, user_id, multiplier, expires_at, source, origin_op_id)"
            " VALUES (?,?,2.0,?,'shop',?), (?,?,2.0,?,'level_claim',NULL)",
            (GUILD, USER, exp, str(op_id), GUILD, USER, exp))
        res = await self._compensate(
            op_id, self._spec(item_name="BoundBoost", internal_type="xp_boost",
                              boost_id=999999, boost_expires_at=exp))
        self.assertTrue(res["complete"], str(res))
        self.assertEqual(
            rows("SELECT source FROM leveling_active_boosts"),
            [("level_claim",)],
            "the purchase's own boost survived, or the independent one died")

    # ── E: canonical keys only, and the legitimate producer shape ───────

    def test_e_non_canonical_keys_are_rejected(self):
        for bad in ("h:+1", "h: 1", "h:01", "h:\u0661", "h:", "h:abc",
                    "i:01", "i: 4", "i:+4", "h:1.0"):
            spec = self._spec(internal_type="temp_role", entry_key=bad)
            ok, problem = TO._validate_delivery_rollback_spec(spec)
            self.assertFalse(ok, f"{bad!r} was accepted")
            self.assertIn("entry_key", problem or "")
        for good in ("h:1", "h:42", "i:7"):
            spec = self._spec(internal_type="temp_role", entry_key=good)
            ok, problem = TO._validate_delivery_rollback_spec(spec)
            if good.startswith("h:"):
                self.assertTrue(ok, f"{good!r} rejected: {problem}")

    # ── F: durable reason, discovery and auditable retirement ───────────

    async def _settled_op(self, name="BoundThing"):
        """A refunded operation, the state a pending rollback really lives in."""
        op_id = await self._op(name)
        await TO.update_purchase(op_id, status=TO.PURCHASE_REFUNDED, refunded=1)
        return op_id

    async def test_f_refused_reason_is_durable_and_discoverable(self):
        op_id = await self._settled_op()
        await self._row("BoundThing", qty=1)
        await self._compensate(
            op_id, self._spec(delivered_inventory=self._forged_snapshot()))
        summaries = await TO._pending_rollback_summaries()
        self.assertIn(str(op_id), summaries)
        self.assertIn("outstanding", summaries[str(op_id)])

        verdict = await TO.rollback_retirement_evidence(op_id)
        self.assertFalse(verdict["safe"], str(verdict))
        self.assertTrue(verdict["evidence"])

        ok, detail = await TO.retire_pending_rollback(op_id, confirmed=True)
        self.assertFalse(ok, "retirement needs an operator note")
        self.assertIn("note", detail)
        ok, detail = await TO.retire_pending_rollback(
            op_id, confirmed=True, note="manual")
        self.assertFalse(ok, f"unattributable row was retired: {detail}")

    async def test_f_retirement_requires_proof_and_records_an_audit_trail(self):
        op_id = await self._settled_op()
        mine = await self._row("BoundThing", qty=1)
        await self._compensate(
            op_id, self._spec(delivered_inventory=self._forged_snapshot()))
        execute("DELETE FROM inventory_items WHERE id=?", (mine[0],))

        verdict = await TO.rollback_retirement_evidence(op_id)
        self.assertTrue(verdict["safe"], str(verdict))

        ok, detail = await TO.retire_pending_rollback(
            op_id, confirmed=True, note="verified in Discord: nothing delivered")
        self.assertTrue(ok, detail)
        op = await TO.get_purchase(op_id)
        self.assertEqual(op["_raw_delivery_rollback"], "")
        self.assertIn("Rollback retired by operator", op["detail"] or "")
        self.assertIn("verified in Discord", op["detail"] or "")

        # Second retirement can neither double-record nor re-run compensation.
        ok2, detail2 = await TO.retire_pending_rollback(
            op_id, confirmed=True, note="again")
        self.assertFalse(ok2, detail2)
        self.assertNotIn("again", (await TO.get_purchase(op_id))["detail"] or "")
        self.assertEqual(
            (await TO.get_purchase(op_id))["detail"].count("Rollback retired"),
            1)

    async def test_f_unsettled_operation_cannot_have_its_rollback_retired(self):
        op_id = await self._op()          # status 'pending': delivery may be live
        await self._row("BoundThing", qty=1)
        await self._compensate(
            op_id, self._spec(delivered_inventory=self._forged_snapshot()))
        execute("DELETE FROM inventory_items WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        verdict = await TO.rollback_retirement_evidence(op_id)
        self.assertFalse(verdict["safe"], str(verdict))
        self.assertIn("settled", verdict["reason"])
        ok, detail = await TO.retire_pending_rollback(
            op_id, confirmed=True, note="too early")
        self.assertFalse(ok, detail)
        self.assertTrue((await TO.get_purchase(op_id))["_raw_delivery_rollback"],
                        "an unsettled operation's descriptor was cleared")

    async def test_f_role_and_boost_retirement_is_refused_while_live(self):
        exp = "2099-01-01T00:00:00+00:00"
        boost_op = await self._settled_op("LiveBoost")
        execute(
            "INSERT INTO leveling_active_boosts"
            " (guild_id, user_id, multiplier, expires_at, source, origin_op_id)"
            " VALUES (?,?,2.0,?,'shop',?)", (GUILD, USER, exp, str(boost_op)))
        await TO.record_pending_delivery_rollback(
            boost_op, self._spec(item_name="LiveBoost",
                                 internal_type="xp_boost",
                                 boost_expires_at=exp), bot=None)
        verdict = await TO.rollback_retirement_evidence(boost_op)
        self.assertFalse(verdict["safe"], str(verdict))
        self.assertIn("still active", verdict["reason"])

        role_op = await self._settled_op("LiveRole")
        mine = await self._row("LiveRole", item_type="role",
                               metadata={"role_id": 702})
        await TO.record_pending_delivery_rollback(
            role_op, self._spec(item_name="LiveRole", internal_type="role",
                                role_id=702, role_added=True,
                                entry_key=f"i:{mine[0]}",
                                delivered_inventory=mine), bot=None)
        verdict = await TO.rollback_retirement_evidence(role_op)
        self.assertFalse(verdict["safe"], str(verdict))
        self.assertIn("Discord", verdict["reason"])


class OperatorCliTests(unittest.IsolatedAsyncioTestCase):
    """The real CLI (`scripts/recover_shop_purchases.py`) against real states.

    The operator path is part of the safety contract, so it is exercised the way
    an operator runs it: a subprocess, a `--db` path, and no `OWNER_ID` in the
    environment (the docs promise `--db` is enough).
    """

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        execute("DELETE FROM shop_purchase_operations")
        execute("DELETE FROM inventory_items")
        execute("DELETE FROM equipped_roles")
        execute("DELETE FROM leveling_active_boosts")

    def _cli(self, *args):
        import os
        import subprocess
        import sys
        from phase1_support import DB_FILE
        env = {k: v for k, v in os.environ.items() if k != "OWNER_ID"}
        proc = subprocess.run(
            [sys.executable, "scripts/recover_shop_purchases.py",
             "--db", str(DB_FILE), *args],
            cwd=str(Path(__file__).resolve().parent),
            env=env, capture_output=True, text=True, timeout=120)
        return proc.returncode, proc.stdout + proc.stderr

    async def _refused_case(self, name="CliThing"):
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name=name, currency="balance",
            amount=100)
        await TO.update_purchase(op_id, status=TO.PURCHASE_REFUNDED, refunded=1)
        # The name exists (so the name-addressed rollback has a target) but the
        # descriptor's snapshot points at a different row id: a conflict the
        # runtime refuses, which is what leaves a descriptor PENDING.
        await set_quantity(GUILD, USER, name, 1, source="shop")
        snapshot = (999999, 1, "custom", "shop", None, None, None)
        await TO.record_pending_delivery_rollback(op_id, {
            "guild_id": GUILD, "user_id": USER, "item_id": 1,
            "item_name": name, "internal_type": "potion",
            "inventory_rolled_back": False, "equip_reconciled": False,
            "role_reconciled": False,
            "delivered_inventory": list(snapshot),
        }, bot=None)
        await TO.compensate_late_delivery(op_id, {
            "guild_id": GUILD, "user_id": USER, "item_id": 1,
            "item_name": name, "internal_type": "potion",
            "inventory_rolled_back": False, "equip_reconciled": False,
            "role_reconciled": False,
            "delivered_inventory": list(snapshot),
        })
        return op_id

    async def test_cli_lists_a_pending_rollback_without_being_asked(self):
        op_id = await self._refused_case()
        rc, out = self._cli()
        self.assertEqual(rc, 0, out)
        self.assertIn(op_id, out)
        self.assertIn("PENDING", out)
        self.assertIn("legacy_no_provenance", out)
        rc, out = self._cli("--pending-rollbacks")
        self.assertEqual(rc, 0, out)
        self.assertIn(op_id, out)
        rc, out = self._cli("--json")
        self.assertEqual(rc, 0, out)
        payload = json.loads(out)
        self.assertIn(op_id, payload["pending_rollbacks"])

    async def test_cli_refuses_to_retire_without_proof_or_a_note(self):
        op_id = await self._refused_case()
        rc, out = self._cli("--op-id", op_id, "--check-rollback")
        self.assertEqual(rc, 1, out)
        self.assertIn("NOT SAFE", out)

        rc, out = self._cli("--op-id", op_id, "--retire-rollback")
        self.assertEqual(rc, 2, out)
        self.assertIn("--yes", out)

        rc, out = self._cli("--op-id", op_id, "--retire-rollback", "--yes")
        self.assertEqual(rc, 2, out)
        self.assertIn("note", out)

        rc, out = self._cli("--op-id", op_id, "--retire-rollback", "--yes",
                            "--note", "tried anyway")
        self.assertEqual(rc, 1, out)
        self.assertIn("Refused", out)
        self.assertIn("none attributable", out)
        self.assertEqual(
            [r[0] for r in rows(
                "SELECT delivery_rollback FROM shop_purchase_operations"
                " WHERE op_id=?", (op_id,))],
            [json.dumps(json.loads(rows(
                "SELECT delivery_rollback FROM shop_purchase_operations"
                " WHERE op_id=?", (op_id,))[0][0]))],
            "a refused retirement must leave the descriptor untouched")
        self.assertIsNone((await TO.get_purchase(op_id))["detail"])

    async def test_cli_retires_only_once_and_keeps_the_audit_trail(self):
        op_id = await self._refused_case()
        execute("DELETE FROM inventory_items WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        rc, out = self._cli("--op-id", op_id, "--check-rollback")
        self.assertEqual(rc, 0, out)
        self.assertIn("SAFE", out)

        rc, out = self._cli("--op-id", op_id, "--retire-rollback", "--yes",
                            "--note", "verified in Discord, nothing delivered")
        self.assertEqual(rc, 0, out)
        op = await TO.get_purchase(op_id)
        self.assertEqual(op["_raw_delivery_rollback"], "")
        self.assertIn("Rollback retired by operator", op["detail"])
        self.assertIn("verified in Discord", op["detail"])

        rc, out = self._cli("--op-id", op_id, "--retire-rollback", "--yes",
                            "--note", "second attempt")
        self.assertEqual(rc, 1, out)
        self.assertEqual(
            (await TO.get_purchase(op_id))["detail"].count("Rollback retired"),
            1, "a duplicate retirement was recorded")

    async def test_cli_reports_a_legacy_unreadable_descriptor_and_keeps_it(self):
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name="LegacyThing",
            currency="balance", amount=100)
        await TO.update_purchase(op_id, status=TO.PURCHASE_REFUNDED, refunded=1)
        execute("UPDATE shop_purchase_operations SET delivery_rollback=?"
                " WHERE op_id=?", ("{not json", op_id))

        rc, out = self._cli()
        self.assertEqual(rc, 0, out)
        self.assertIn("descriptor is unreadable", out)
        self.assertIn("preserved for diagnosis", out)

        rc, out = self._cli("--op-id", op_id, "--check-rollback")
        self.assertEqual(rc, 1, out)
        self.assertIn("unreadable", out)

        rc, out = self._cli("--op-id", op_id, "--retire-rollback", "--yes",
                            "--note", "give up")
        self.assertEqual(rc, 1, out)
        self.assertEqual(
            rows("SELECT delivery_rollback FROM shop_purchase_operations"
                 " WHERE op_id=?", (op_id,)),
            [("{not json",)],
            "the unreadable descriptor must be preserved as evidence")


# ── 13. D1-D5 regressions from the independent review ──────────────────────

def producer_spec(name="ReviewPotion", internal_type="potion", **extra):
    """The descriptor `cogs/shop.py` actually builds, key for key.

    `entry_key` is explicitly `None` for every delivery that has no key (potions,
    titles, untimed custom items, and the permanent-role path before
    `equip_role` returns one), so a consumer that assumes a string crashes on
    the most common shape in production rather than on an edge case.
    """
    spec = {
        "op_id": None,
        "guild_id": GUILD,
        "user_id": USER,
        "item_id": 1,
        "item_name": name,
        "internal_type": internal_type,
        "category": None,
        "role_id": None,
        "entry_key": None,
        "role_added": True,
        "prior_inventory": None,
        "delivered_inventory": None,
        "boost_id": None,
        "boost_expires_at": None,
        "boost_source": None,
        "inventory_rolled_back": False,
        "equip_reconciled": False,
        "role_reconciled": False,
        "retry_entry_key": None,
    }
    spec.update(extra)
    return spec


# ── 14. `_complete_linked_rollback` (the late-rollback completion write) ───

class LinkedRollbackCompletionTests(unittest.IsolatedAsyncioTestCase):
    """Covers the helper that clears `delivery_rollback` after a holding retired.

    The observable contract is the DURABLE column, so every assertion re-reads it
    through a fresh connection (`rows()`) rather than trusting the returned
    outcome. That is also how the commit-ownership cases are proved: a reported
    `cleared` that was never committed is invisible from another connection.
    """

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("shop_purchase_operations", "inventory_items",
                      "equipped_roles", "leveling_active_boosts",
                      "timed_holdings"):
            execute(f"DELETE FROM {table}")

    async def _op(self, name="LinkedThing", status=None):
        """A refunded operation (the settled state that permits completion)."""
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name=name, currency="balance",
            amount=100)
        await TO.update_purchase(op_id, status=status or TO.PURCHASE_REFUNDED,
                                 refunded=1)
        return op_id

    async def _undelivered_op(self, name="LinkedThing"):
        """A still-pending operation: the only state `delivered` can follow."""
        return await TO.open_purchase(
            GUILD, USER, item_id=1, item_name=name, currency="balance",
            amount=100)

    def _raw(self, op_id):
        return rows("SELECT delivery_rollback FROM shop_purchase_operations"
                    " WHERE op_id=?", (op_id,))[0][0]

    def _pending_spec(self, name="LinkedThing"):
        return {"guild_id": GUILD, "user_id": USER, "item_id": 1,
                "item_name": name, "internal_type": "potion",
                "inventory_rolled_back": False, "equip_reconciled": False,
                "role_reconciled": False, "entry_key": None,
                "delivered_inventory": [999999, 1, "potion", "shop",
                                        None, None, None]}

    async def _pending(self, name="LinkedThing", status=None, refunded=True):
        op_id = (await self._op(name, status=status) if refunded
                 else await self._undelivered_op(name))
        await TO.record_pending_delivery_rollback(
            op_id, self._pending_spec(name), bot=None)
        self.assertTrue(self._raw(op_id), "fixture did not persist a descriptor")
        return op_id

    async def _deliver(self, op_id):
        """Move an operation to `delivered`, asserting the guard let it through.

        `update_purchase` only allows the delivered transition out of
        pending/uncertain/failed with nothing refunded or returned, so a silently
        unmatched update would leave this test asserting the wrong status.
        """
        await TO.update_purchase(op_id, status=TO.PURCHASE_DELIVERED)
        self.assertEqual(
            rows("SELECT status FROM shop_purchase_operations WHERE op_id=?",
                 (op_id,)), [(TO.PURCHASE_DELIVERED,)],
            "fixture could not reach the delivered status")

    # ── refused states ──────────────────────────────────────────────────

    async def test_delivered_operation_refuses_and_preserves_the_descriptor(self):
        # Goods were kept: no refund, and the rollback is still pending because
        # the delivery path recorded it and never completed it.
        op_id = await self._pending("LinkedDelivered", refunded=False)
        await self._deliver(op_id)
        before = self._raw(op_id)

        outcome, detail = await TO._complete_linked_rollback(op_id)

        self.assertEqual(outcome, "refused", detail)
        self.assertIn("delivered", detail or "")
        self.assertEqual(self._raw(op_id), before,
                         "a delivered operation's descriptor was overwritten")

    async def test_malformed_descriptor_is_preserved_byte_for_byte(self):
        for label, raw in (("unparseable", "{not json"),
                           ("non-object", "[1, 2]"),
                           ("empty object", "{}"),
                           ("null", "null")):
            op_id = await self._op(f"LinkedMalformed{abs(hash(label)) % 1000}")
            execute("UPDATE shop_purchase_operations SET delivery_rollback=?"
                    " WHERE op_id=?", (raw, op_id))
            outcome, detail = await TO._complete_linked_rollback(op_id)
            self.assertIn(outcome, ("malformed", "refused"),
                          f"{label}: {outcome} / {detail}")
            self.assertEqual(self._raw(op_id), raw,
                             f"{label}: the descriptor was rewritten")

    async def test_null_descriptor_is_never_fabricated(self):
        op_id = await self._op("LinkedNull")
        self.assertIsNone(self._raw(op_id))

        outcome, detail = await TO._complete_linked_rollback(op_id)

        self.assertEqual(outcome, "malformed", detail)
        self.assertIn("no durable descriptor", detail or "")
        self.assertIsNone(
            self._raw(op_id),
            "the helper created a descriptor where there was none")

    async def test_unknown_operation_refuses_safely(self):
        outcome, detail = await TO._complete_linked_rollback("no-such-op-id")
        self.assertEqual(outcome, "malformed", detail)
        self.assertIn("not found", detail or "")
        self.assertEqual(
            rows("SELECT COUNT(*) FROM shop_purchase_operations"), [(0,)])

    async def test_completed_sentinel_is_an_idempotent_noop(self):
        op_id = await self._op("LinkedDone")
        execute("UPDATE shop_purchase_operations SET delivery_rollback='',"
                " detail='kept' WHERE op_id=?", (op_id,))
        before = rows("SELECT delivery_rollback, detail"
                      " FROM shop_purchase_operations WHERE op_id=?", (op_id,))

        for _ in range(3):
            outcome, detail = await TO._complete_linked_rollback(op_id)
            self.assertEqual(outcome, "already", detail)

        self.assertEqual(
            rows("SELECT delivery_rollback, detail"
                 " FROM shop_purchase_operations WHERE op_id=?", (op_id,)),
            before, "repeated completions mutated the finished row")

    # ── the successful path, including the commit ───────────────────────

    async def test_settled_pending_descriptor_is_cleared_and_committed(self):
        op_id = await self._pending("LinkedClear")

        outcome, detail = await TO._complete_linked_rollback(op_id)

        self.assertEqual(outcome, "cleared", detail)
        # `rows()` opens its own connection: this only sees the value if the
        # helper's own commit actually happened.
        self.assertEqual(self._raw(op_id), "",
                         "the reported clear was not committed to the database")

    async def test_cleared_path_is_idempotent_across_passes(self):
        op_id = await self._pending("LinkedClearTwice")
        first, _ = await TO._complete_linked_rollback(op_id)
        second, detail = await TO._complete_linked_rollback(op_id)
        self.assertEqual(first, "cleared")
        self.assertEqual(second, "already", detail)
        self.assertEqual(self._raw(op_id), "")

    # ── compare-and-swap against a concurrent writer ────────────────────

    async def test_a_concurrent_advance_is_not_overwritten(self):
        op_id = await self._pending("LinkedRace")
        newer = json.dumps({**self._pending_spec("LinkedRace"),
                            "inventory_rolled_back": True,
                            "last_error": "written by another process"})
        real_update = TO.update_purchase
        calls = {"n": 0}

        async def racing_update(oid, **kwargs):
            if calls["n"] == 0 and kwargs.get("delivery_rollback") == "":
                calls["n"] += 1
                # Another process advances the descriptor between this call's
                # read and its compare-and-swap write.
                execute("UPDATE shop_purchase_operations"
                        " SET delivery_rollback=? WHERE op_id=?", (newer, oid))
            return await real_update(oid, **kwargs)

        with patch.object(TO, "update_purchase", side_effect=racing_update):
            outcome, detail = await TO._complete_linked_rollback(op_id)

        self.assertEqual(calls["n"], 1,
                         "the concurrent advance never ran: test is vacuous")
        self.assertEqual(outcome, "already", detail)
        self.assertEqual(self._raw(op_id), newer,
                         "a stale completion overwrote a newer descriptor")
        self.assertEqual(json.loads(self._raw(op_id))["inventory_rolled_back"],
                         True)

    # ── connection / transaction ownership ──────────────────────────────

    async def test_caller_owned_transaction_is_not_committed_by_the_helper(self):
        import aiosqlite
        from phase1_support import DB_FILE

        op_id = await self._pending("LinkedCallerTx")
        async with aiosqlite.connect(DB_FILE) as conn:
            outcome, detail = await TO._complete_linked_rollback(op_id, db=conn)
            self.assertEqual(outcome, "cleared", detail)
            # Still uncommitted: another connection cannot see the sentinel.
            self.assertTrue(
                self._raw(op_id),
                "the helper committed a transaction it does not own")
            await conn.rollback()

        self.assertTrue(
            self._raw(op_id),
            "a rolled-back caller transaction still cleared the descriptor")

    async def test_caller_commit_makes_the_clear_durable(self):
        import aiosqlite
        from phase1_support import DB_FILE

        op_id = await self._pending("LinkedCallerCommit")
        async with aiosqlite.connect(DB_FILE) as conn:
            outcome, _ = await TO._complete_linked_rollback(op_id, db=conn)
            self.assertEqual(outcome, "cleared")
            await conn.commit()
        self.assertEqual(self._raw(op_id), "",
                         "a committed caller transaction did not persist")

    async def test_caller_transaction_still_refuses_a_delivered_operation(self):
        import aiosqlite
        from phase1_support import DB_FILE

        # Goods were kept: no refund, and the rollback is still pending because
        # the delivery path recorded it and never completed it.
        op_id = await self._pending("LinkedCallerDelivered", refunded=False)
        await self._deliver(op_id)
        before = self._raw(op_id)
        async with aiosqlite.connect(DB_FILE) as conn:
            outcome, _ = await TO._complete_linked_rollback(op_id, db=conn)
            self.assertEqual(outcome, "refused")
            await conn.commit()
        self.assertEqual(self._raw(op_id), before)


class SameRoleSlotRaceTests(unittest.IsolatedAsyncioTestCase):
    """One Discord role, two holdings, two slot operations in flight.

    The equip slot is a *single Discord role*, so `equip_role` and `unequip_role`
    cannot decide independently: `equip_role` skips `add_roles` when it sees the
    role already worn, and `unequip_role` removes the role and only afterwards
    writes the slot. Interleaved on the same member, the stale removal strips a
    role the newer equip deliberately left in place: the durable slot names an
    equip the member does not wear. The conditional DELETE cannot help - it only
    decides which row survives, not what Discord shows.
    """

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("equipped_roles", "inventory_items", "timed_holdings"):
            execute(f"DELETE FROM {table}")

    async def _same_role_pair(self, role_id):
        """One permanent and one timed holding of the SAME Discord role."""
        role = role_stub(role_id, "SameRoleItem")
        _, person, bot, guild = purchase_ctx(granted_role=role)
        guild.get_role = lambda rid: role if int(rid) == int(role_id) else None
        person.roles = [role]

        added = []

        async def _add(target, reason=None):
            added.append(int(target.id))
            if target not in person.roles:
                person.roles.append(target)

        person.add_roles = AsyncMock(side_effect=_add)

        execute("INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,"
                "quantity,metadata,source) VALUES (?,?,'SameRolePerm','role',1,?,'shop')",
                (GUILD, USER, f'{{"role_id": {int(role_id)}}}'))
        inv_id = rows("SELECT id FROM inventory_items WHERE guild_id=? AND user_id=?"
                      " AND item_name='SameRolePerm'", (GUILD, USER))[0][0]
        permanent_key = f"i:{inv_id}"

        holding_id = await TO.grant_timed_holding(
            GUILD, USER, "SameRoleTimed", expires_at=iso_in(5),
            item_type="temp_role", metadata={"role_id": int(role_id)},
            role_id=int(role_id), source="shop")
        timed_key = f"h:{holding_id}"

        return {"role": role, "person": person, "bot": bot, "guild": guild,
                "added": added, "permanent": permanent_key, "timed": timed_key,
                "item_permanent": "SameRolePerm", "item_timed": "SameRoleTimed"}

    async def _wait_in_window(self, task, budget=1.5):
        """Let `task` finish inside the current await window if it can.

        Returns True when the concurrent operation completed while the caller
        was suspended - which the unfixed code allows and a serialised
        implementation must not - and False when it is still waiting its turn.
        """
        import asyncio
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=budget)
            return True
        except asyncio.TimeoutError:
            return False

    async def test_equip_of_the_same_role_during_an_unequip_keeps_it_worn(self):
        """The reported race: the surviving slot must match what Discord shows."""
        import asyncio
        from utils.equip_engine import record_equipped, unequip_role, equip_role

        ctx = await self._same_role_pair(9631)
        role, person = ctx["role"], ctx["person"]
        await record_equipped(GUILD, USER, ctx["item_permanent"],
                              role_id=9631, entry_key=ctx["permanent"],
                              role_added=True)

        window = {}

        async def _racing_remove(target, reason=None):
            # A legitimate equip of ANOTHER holding of the same role, exactly as
            # a second click / another device would issue it.
            task = asyncio.create_task(
                equip_role(ctx["bot"], GUILD, USER, ctx["item_timed"],
                           entry_key=ctx["timed"]))
            window["task"] = task
            window["finished_in_window"] = await self._wait_in_window(task)
            person.roles = [r for r in person.roles if r.id != target.id]

        person.remove_roles = AsyncMock(side_effect=_racing_remove)

        result = await unequip_role(ctx["bot"], GUILD, USER,
                                    ctx["item_permanent"],
                                    entry_key=ctx["permanent"])
        equip_result = await window["task"]

        slot = await get_equipped(GUILD, USER)
        self.assertTrue(equip_result.get("success"), equip_result)
        self.assertEqual(slot["entry_key"], ctx["timed"],
                         "the slot must belong to the holding that was equipped")
        self.assertIn(
            role, person.roles,
            "the database records the role as equipped but the member does not "
            f"wear it (concurrent equip completed in the window: "
            f"{window['finished_in_window']})")
        self.assertEqual(ctx["added"], [9631],
                         "the surviving equip had to re-add the role itself")
        # The unequip clears the entry it validated BEFORE the queued grant
        # records the new holding, so it succeeds; the grant owns the slot. A
        # `success or error` style check would also accept the old behaviour
        # (refused because the slot had changed), which is the opposite result.
        self.assertTrue(result["success"], result)
        self.assertFalse(
            window["finished_in_window"],
            "the concurrent equip ran to completion inside the unequip's Discord "
            "await, so nothing serialises the two operations")
        # The stale unequip must never claim it removed the new holding.
        self.assertFalse(
            result.get("success") and result.get("item_name") == ctx["item_timed"],
            result)

    async def test_a_later_unequip_still_clears_the_serialised_slot(self):
        """The fix must not leave a slot (or role) that can no longer be cleared."""
        import asyncio
        from utils.equip_engine import record_equipped, unequip_role, equip_role

        ctx = await self._same_role_pair(9632)
        role, person = ctx["role"], ctx["person"]
        await record_equipped(GUILD, USER, ctx["item_permanent"],
                              role_id=9632, entry_key=ctx["permanent"],
                              role_added=True)

        window = {}

        async def _racing_remove(target, reason=None):
            task = asyncio.create_task(
                equip_role(ctx["bot"], GUILD, USER, ctx["item_timed"],
                           entry_key=ctx["timed"]))
            window["task"] = task
            await self._wait_in_window(task)
            person.roles = [r for r in person.roles if r.id != target.id]

        person.remove_roles = AsyncMock(side_effect=_racing_remove)
        await unequip_role(ctx["bot"], GUILD, USER, ctx["item_permanent"],
                           entry_key=ctx["permanent"])
        await window["task"]

        # The racing stub exists to create exactly ONE concurrent equip. Left
        # installed, the second unequip would spawn a second equip task that
        # nothing awaits: it races this test's own assertions, and when the
        # event loop closes with it still pending, the aiosqlite connection it
        # opened is never closed - its non-daemon worker thread then keeps the
        # interpreter alive at shutdown (the suite hangs after printing its
        # summary). Restore a plain stub before the follow-up unequip.
        person.remove_roles = AsyncMock(
            side_effect=lambda target, reason=None: person.roles.remove(target)
            if target in person.roles else None)

        later = await unequip_role(ctx["bot"], GUILD, USER, ctx["item_timed"],
                                   entry_key=ctx["timed"])

        self.assertTrue(later.get("success"), later)
        self.assertIsNone(await get_equipped(GUILD, USER))
        self.assertNotIn(role, person.roles,
                         "the later unequip left the role worn with no slot")


class SlotConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    """Every role-bearing path that decides "is the role worn?" needs one gate.

    `equip_role` and `unequip_role` are serialised per member, but a timed grant,
    an expiry and the legacy temp-role sweep are the same kind of operation: each
    reads the member's roles, acts on Discord, and writes the single
    `equipped_roles` row. Outside the same lock they interleave inside each
    other's Discord await, and the durable slot ends up naming an equip the
    member does not wear - a state no read path repairs, because the later
    operation already saw the role present and skipped adding it.
    """

    WINDOW = 0.75   # how long a competing operation is watched for

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("equipped_roles", "inventory_items", "timed_holdings",
                      "temp_roles"):
            execute(f"DELETE FROM {table}")

    # ── fixtures ────────────────────────────────────────────────────────

    def _world(self, role_ids, worn=()):
        roles = {rid: role_stub(rid, f"SlotRole{rid}") for rid in role_ids}
        person = member()
        person.roles = [roles[rid] for rid in worn]
        person.add_roles = AsyncMock()
        person.remove_roles = AsyncMock()
        guild = SimpleNamespace(
            id=GUILD, owner_id=99,
            me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
            get_role=lambda rid: roles.get(int(rid)),
            get_member=lambda uid: person if uid == person.id else None,
            fetch_member=AsyncMock(return_value=person),  # fresh Discord read
        )
        bot = SimpleNamespace(
            get_guild=lambda gid: guild if gid == GUILD else None)
        return person, guild, bot, roles

    def _faithful_roles(self, person, gate):
        """add_roles/remove_roles that really update `person.roles`.

        `gate(kind, role)` is awaited at the very start of the Discord call, so a
        test can hold that operation inside its own await window.
        """
        async def _add(role, reason=None):
            await gate("add", role)
            if role not in person.roles:
                person.roles.append(role)

        async def _remove(role, reason=None):
            await gate("remove", role)
            person.roles = [r for r in person.roles if r.id != role.id]

        person.add_roles = AsyncMock(side_effect=_add)
        person.remove_roles = AsyncMock(side_effect=_remove)

    async def _holding(self, role_id, name, *, expired=False):
        holding_id = await TO.grant_timed_holding(
            GUILD, USER, name,
            expires_at=(iso_in(-2) if expired else iso_in(5)),
            item_type="temp_role", metadata={"role_id": int(role_id)},
            role_id=int(role_id), source="shop")
        return holding_id, f"h:{holding_id}"

    def _permanent(self, role_id, name):
        execute("INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,"
                "quantity,metadata,source) VALUES (?,?,?,'role',1,?,'shop')",
                (GUILD, USER, name, json.dumps({"role_id": int(role_id)})))
        inv_id = rows("SELECT id FROM inventory_items WHERE guild_id=? AND user_id=?"
                      " AND item_name=?", (GUILD, USER, name))[0][0]
        return f"i:{inv_id}"

    async def _settle(self, task):
        """True when `task` completed while the caller was suspended."""
        try:
            await asyncio.wait_for(asyncio.shield(task),
                                   timeout=self.WINDOW)
            return True
        except asyncio.TimeoutError:
            return False

    def _slot(self):
        found = rows("SELECT item_name, entry_key, role_id FROM equipped_roles")
        return found[0] if found else None

    def _worn_ids(self, person):
        return {r.id for r in person.roles}

    # ── R1: timed grant vs an in-flight unequip ─────────────────────────

    async def test_a_timed_grant_keeps_the_role_it_equipped(self):
        person, guild, bot, roles = self._world([9641], worn=[9641])
        _, owner_key = await self._holding(9641, "SlotOwner")
        await EE.record_equipped(GUILD, USER, "SlotOwner", role_id=9641,
                              entry_key=owner_key, role_added=True)
        seen = {}

        async def gate(kind, target):
            if kind != "remove":
                return
            seen["grant"] = asyncio.create_task(TO.grant_timed_product(
                bot, GUILD, USER, item_name="SlotRebuy", duration_hours=5,
                item_type="temp_role", role_id=9641, source="shop"))
            seen["ran_in_window"] = await self._settle(seen["grant"])

        self._faithful_roles(person, gate)
        result = await EE.unequip_role(bot, GUILD, USER, "SlotOwner",
                                    entry_key=owner_key)
        granted = await seen["grant"]

        slot = self._slot()
        self.assertTrue(granted["success"], granted)
        self.assertIsNotNone(slot, "no slot survived the pair of operations")
        self.assertEqual(slot[1], granted["entry_key"],
                         "the durable slot must name the newly granted holding")
        self.assertIn(roles[9641], person.roles,
                      "the slot names a holding whose role the member does not "
                      "wear")

        self.assertFalse(
            seen["ran_in_window"],
            "the grant ran to completion inside the unequip's Discord await")

    # ── R2: expiry vs a rebuy of the same role ──────────────────────────

    async def test_expiry_does_not_strip_the_role_a_rebuy_now_needs(self):
        person, guild, bot, roles = self._world([9661], worn=[9661])
        old_id, old_key = await self._holding(9661, "SlotExpired", expired=True)
        await EE.record_equipped(GUILD, USER, "SlotExpired", role_id=9661,
                              entry_key=old_key, role_added=True)
        seen = {}

        async def gate(kind, target):
            if kind != "remove":
                return
            seen["grant"] = asyncio.create_task(TO.grant_timed_product(
                bot, GUILD, USER, item_name="SlotRebuy", duration_hours=5,
                item_type="temp_role", role_id=9661, source="shop"))
            seen["ran_in_window"] = await self._settle(seen["grant"])

        self._faithful_roles(person, gate)
        holding = (await TO.expired_holdings(limit=None))[0]
        outcome = await TO.expire_one(bot, holding)
        granted = await seen["grant"]

        self.assertEqual(outcome["status"], "removed", outcome)
        self.assertEqual(
            rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?", (old_id,)),
            [(0,)], "the expired holding must still be retired")
        self.assertTrue(granted["success"], granted)
        self.assertEqual(
            rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?",
                 (int(granted["entry_key"].split(":")[1]),)),
            [(1,)], "the new paid holding must remain live")
        self.assertEqual(self._slot()[1], granted["entry_key"],
                         "the slot must name the live holding")
        self.assertIn(roles[9661], person.roles,
                      "expiry stripped the role the new holding needs")
        self.assertFalse(
            seen["ran_in_window"],
            "the rebuy ran to completion inside the expiry's Discord await")

    # ── R3: a locked equip vs the timed-grant swap ──────────────────────

    async def test_an_equip_does_not_orphan_a_role_against_a_timed_grant(self):
        person, guild, bot, roles = self._world([9651, 9652, 9653],
                                                worn=[9651])
        await EE.record_equipped(GUILD, USER, "SlotA", role_id=9651,
                              entry_key="i:a", role_added=True)
        perm = self._permanent(9652, "SlotB")

        async def _noop(kind, role):
            return None

        self._faithful_roles(person, _noop)

        release = asyncio.Event()
        stalled = asyncio.Event()
        real_record = EE.record_equipped
        calls = {"n": 0}

        async def _record(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                # The grant has already read the old slot inside
                # swap_and_record_equipped; hold it at its slot write.
                stalled.set()
                await release.wait()
            return await real_record(*args, **kwargs)

        with patch.object(EE, "record_equipped", side_effect=_record):
            grant = asyncio.create_task(TO.grant_timed_product(
                bot, GUILD, USER, item_name="SlotTimed", duration_hours=5,
                item_type="temp_role", role_id=9653, source="shop"))
            await asyncio.wait_for(stalled.wait(), timeout=2)
            equip = asyncio.create_task(equip_role(
                bot, GUILD, USER, "SlotB", entry_key=perm))
            ran_in_window = await self._settle(equip)
            release.set()
            granted, equipped = await asyncio.gather(grant, equip)

        self.assertTrue(granted["success"], granted)
        self.assertTrue(equipped["success"], equipped)
        slot = self._slot()
        self.assertIsNotNone(slot, "no slot survived the pair of operations")
        self.assertEqual(
            self._worn_ids(person), {slot[2]},
            "exactly the role the durable slot names must be worn; worn="
            f"{sorted(self._worn_ids(person))}, slot role={slot[2]}")
        self.assertFalse(
            ran_in_window,
            "the equip ran to completion inside the grant's slot write")

    # ── R4: expiry vs a permanent same-role equip ───────────────────────

    async def test_expiry_does_not_strip_a_role_a_permanent_equip_selected(self):
        person, guild, bot, roles = self._world([9671], worn=[9671])
        old_id, old_key = await self._holding(9671, "SlotExpiredPerm",
                                              expired=True)
        await EE.record_equipped(GUILD, USER, "SlotExpiredPerm", role_id=9671,
                              entry_key=old_key, role_added=True)
        seen = {}

        async def gate(kind, target):
            if kind != "remove":
                return
            # The permanent entry is bought now, inside the expiry's await: it
            # did not exist when expiry made its entitlement decision.
            seen["perm"] = self._permanent(9671, "SlotPermSameRole")
            seen["equip"] = asyncio.create_task(equip_role(
                bot, GUILD, USER, "SlotPermSameRole", entry_key=seen["perm"]))
            seen["ran_in_window"] = await self._settle(seen["equip"])

        self._faithful_roles(person, gate)
        holding = (await TO.expired_holdings(limit=None))[0]
        outcome = await TO.expire_one(bot, holding)
        equipped = await seen["equip"]

        self.assertEqual(outcome["status"], "removed", outcome)
        self.assertEqual(
            rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?", (old_id,)),
            [(0,)], "the expired holding must still be retired")
        self.assertEqual(self._slot()[1], seen["perm"],
                         "the permanent entry must own the slot")
        self.assertIn(roles[9671], person.roles,
                      "expiry stripped the role the permanent entry needs")
        self.assertFalse(
            seen["ran_in_window"],
            "the equip ran to completion inside the expiry's Discord await")

    # ── R5: the legacy temp-role sweep ──────────────────────────────────

    async def test_the_legacy_temp_role_sweep_keeps_a_concurrent_grant_alive(self):
        person, guild, bot, roles = self._world([9681], worn=[9681])
        execute("INSERT INTO temp_roles (guild_id,user_id,role_id,expires_at,source)"
                " VALUES (?,?,?,?,'shop')", (GUILD, USER, 9681, iso_in(-2)))
        seen = {}

        async def gate(kind, target):
            if kind != "remove":
                return
            seen["grant"] = asyncio.create_task(TO.grant_timed_product(
                bot, GUILD, USER, item_name="SlotSweepRebuy", duration_hours=5,
                item_type="temp_role", role_id=9681, source="shop"))
            seen["ran_in_window"] = await self._settle(seen["grant"])

        self._faithful_roles(person, gate)
        from cogs.shop import Shop

        class _CogShim:
            """`self` for the real sweep coroutine, with no cog scaffolding.

            The coroutine is run on both source layouts: before the refactor the
            whole per-row body was inline in `temp_role_cleanup`, afterwards it
            calls `_retire_expired_temp_role`. Binding the helper only when the
            implementation has it keeps the failure against the old tree
            behavioural (the role really is stripped) instead of an
            AttributeError from the fixture.
            """

            def __init__(self, bot):
                self.bot = bot

        if hasattr(Shop, "_retire_expired_temp_role"):
            _CogShim._retire_expired_temp_role = Shop._retire_expired_temp_role

        await Shop.temp_role_cleanup.coro(_CogShim(bot))
        granted = await seen["grant"]

        self.assertEqual(rows("SELECT COUNT(*) FROM temp_roles"), [(0,)],
                         "the swept legacy row must still be deleted")
        self.assertTrue(granted["success"], granted)
        self.assertEqual(self._slot()[1], granted["entry_key"],
                         "the slot must name the live holding")
        self.assertIn(roles[9681], person.roles,
                      "the legacy sweep stripped a role a live holding needs")
        self.assertFalse(
            seen["ran_in_window"],
            "the grant ran to completion inside the sweep's Discord await")


class SlotLockLifecycleTests(unittest.IsolatedAsyncioTestCase):
    """The slot gate must be released by every exit path, and stay per member.

    These are guards for the coordination added around grants, expiry and the
    legacy sweep; they do not reproduce a defect on the pre-lock code (which had
    no gate to leak). They exist because a lock held across Discord awaits is
    only safe if an exception, a cancellation, or a different member's work
    leaves it usable.
    """

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("equipped_roles", "inventory_items", "timed_holdings",
                      "temp_roles"):
            execute(f"DELETE FROM {table}")

    def _world(self, person, roles):
        guild = SimpleNamespace(
            id=GUILD, owner_id=99,
            me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
            get_role=lambda rid: roles.get(int(rid)),
            get_member=lambda uid: person if uid == person.id else None,
            fetch_member=AsyncMock(return_value=person),  # fresh Discord read
        )
        return SimpleNamespace(
            get_guild=lambda gid: guild if gid == GUILD else None)

    async def test_a_failed_grant_releases_the_slot_gate(self):
        role = role_stub(9711, "LifecycleRole")
        person = member()
        person.roles = [role]
        bot = self._world(person, {9711: role})

        async def _boom(target, reason=None):
            raise RuntimeError("Discord said no")

        person.add_roles = AsyncMock(side_effect=_boom)
        person.remove_roles = AsyncMock()
        person.roles = []      # force the add path

        failed = await TO.grant_timed_product(
            bot, GUILD, USER, item_name="LifecycleRole", duration_hours=5,
            item_type="temp_role", role_id=9711, source="shop")
        self.assertFalse(failed["success"], failed)

        # The gate must still be free: a new equip of an owned entry completes.
        execute("INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,"
                "quantity,metadata,source) VALUES (?,?,'LifecyclePerm','role',1,?,'shop')",
                (GUILD, USER, json.dumps({"role_id": 9712})))
        role2 = role_stub(9712, "LifecyclePerm")
        person.roles = []
        person.add_roles = AsyncMock(
            side_effect=lambda target, reason=None: person.roles.append(target))
        # `_world`'s get_role closure must know the second role too.
        bot = self._world(person, {9711: role, 9712: role2})
        perm = f"i:{rows('SELECT id FROM inventory_items WHERE item_name=?', ('LifecyclePerm',))[0][0]}"

        equipped = await asyncio.wait_for(
            equip_role(bot, GUILD, USER, "LifecyclePerm", entry_key=perm),
            timeout=5)
        self.assertTrue(equipped["success"], equipped)

    async def test_a_cancelled_expiry_releases_the_slot_gate(self):
        role = role_stub(9721, "CancelledRole")
        person = member()
        person.roles = [role]
        bot = self._world(person, {9721: role})
        entered = asyncio.Event()

        async def _hanging_remove(target, reason=None):
            entered.set()
            await asyncio.Event().wait()      # never completes by itself

        person.remove_roles = AsyncMock(side_effect=_hanging_remove)
        holding_id = await TO.grant_timed_holding(
            GUILD, USER, "CancelledRole", expires_at=iso_in(-2),
            item_type="temp_role", metadata={"role_id": 9721},
            role_id=9721, source="shop")
        await EE.record_equipped(GUILD, USER, "CancelledRole", role_id=9721,
                                 entry_key=f"h:{holding_id}", role_added=True)
        holding = (await TO.expired_holdings(limit=None))[0]

        task = asyncio.create_task(TO.expire_one(bot, holding))
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        # The interrupted expiry kept its retry marker and released the gate.
        self.assertEqual(
            rows("SELECT COUNT(*) FROM timed_holdings WHERE id=?", (holding_id,)),
            [(1,)], "a cancelled expiry must keep its row as the retry marker")
        person.remove_roles = AsyncMock()
        person.roles = []
        freed = await asyncio.wait_for(
            EE.unequip_role(bot, GUILD, USER, "CancelledRole",
                            entry_key=f"h:{holding_id}"),
            timeout=5)
        # The stale expired entry cannot be manually unequipped; the expiry
        # retry owns its cleanup, and the timeout verifies the lock was freed.
        self.assertFalse(freed["success"], freed)
        retried = await asyncio.wait_for(TO.expire_one(bot, holding), timeout=5)
        self.assertEqual(retried["status"], "removed")
        self.assertIsNone(await get_equipped(GUILD, USER))

    async def test_one_members_slot_work_does_not_block_another(self):
        """The gate is per member: a stalled grant must not stall the guild."""
        role = role_stub(9731, "SharedRole")
        other = 555
        mine = member()
        mine.roles = []
        theirs = member()
        theirs.id = other
        theirs.roles = []
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _slow_add(target, reason=None):
            entered.set()
            await release.wait()
            theirs.roles.append(target)

        theirs.add_roles = AsyncMock(side_effect=_slow_add)
        guild = SimpleNamespace(
            id=GUILD, owner_id=99,
            me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
            get_role=lambda rid: role if int(rid) == 9731 else None,
            get_member=lambda uid: {USER: mine, other: theirs}.get(uid),
            fetch_member=AsyncMock(side_effect=lambda uid: {USER: mine, other: theirs}[uid]),  # fresh Discord read
        )
        bot = SimpleNamespace(
            get_guild=lambda gid: guild if gid == GUILD else None)

        stalled = asyncio.create_task(TO.grant_timed_product(
            bot, GUILD, other, item_name="OtherMemberItem", duration_hours=5,
            item_type="temp_role", role_id=9731, source="shop"))
        await asyncio.wait_for(entered.wait(), timeout=5)

        # A different member's slot work must complete while that one is stuck:
        # if the gate were global, this equip would wait out the timeout.
        spare = role_stub(9732, "SpareRole")
        guild.get_role = lambda rid: {9731: role, 9732: spare}.get(int(rid))
        execute("INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,"
                "quantity,metadata,source) VALUES (?,?,'SpareItem','role',1,?,'shop')",
                (GUILD, USER, json.dumps({"role_id": 9732})))
        spare_key = "i:%d" % rows(
            "SELECT id FROM inventory_items WHERE item_name='SpareItem'")[0][0]
        mine.add_roles = AsyncMock(
            side_effect=lambda target, reason=None: mine.roles.append(target))
        equipped = await asyncio.wait_for(
            EE.equip_role(bot, GUILD, USER, "SpareItem", entry_key=spare_key),
            timeout=5)
        self.assertTrue(equipped["success"], equipped)
        mine_holding = await asyncio.wait_for(
            TO.grant_timed_holding(GUILD, USER, "Unrelated", expires_at=iso_in(3),
                                   item_type="shop_custom", source="shop"),
            timeout=5)
        self.assertIsInstance(mine_holding, int)

        release.set()
        granted = await stalled
        self.assertTrue(granted["success"], granted)


class LateCompensationSlotTests(unittest.IsolatedAsyncioTestCase):
    """A late-delivery compensation is a role remover like any other.

    `compensate_late_delivery` asks `role_still_entitled`, then calls
    `remove_roles`. Between those two the answer can change: a rebuy that lands
    in the removal's Discord await records a live holding and an equip slot for
    the very role the compensation is about to strip. The entitlement check
    cannot see it, because it already ran.
    """

    WINDOW = 0.75

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("shop_purchase_operations", "inventory_items",
                      "equipped_roles", "timed_holdings", "temp_roles"):
            execute(f"DELETE FROM {table}")

    @staticmethod
    def _role_snapshot(role_id, quantity=1):
        return [1, quantity, "role", "shop",
                json.dumps({"role_id": int(role_id), "expires_at": None}),
                "2026-01-01 00:00:00", "2026-01-01 00:00:00"]

    def _world(self, role_id, worn=True):
        role = role_stub(role_id, "LateComp")
        person = member()
        person.roles = [role] if worn else []
        person.add_roles = AsyncMock()
        person.remove_roles = AsyncMock()
        guild = SimpleNamespace(
            id=GUILD, owner_id=99,
            me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
            get_role=lambda rid: role if int(rid) == int(role_id) else None,
            get_member=lambda uid: person if uid == person.id else None,
            fetch_member=AsyncMock(return_value=person),  # fresh Discord read
        )
        bot = SimpleNamespace(
            get_guild=lambda gid: guild if gid == GUILD else None)
        return role, person, bot

    def _faithful(self, person, gate):
        async def _add(target, reason=None):
            await gate("add", target)
            if target not in person.roles:
                person.roles.append(target)

        async def _remove(target, reason=None):
            await gate("remove", target)
            person.roles = [r for r in person.roles if r.id != target.id]

        person.add_roles = AsyncMock(side_effect=_add)
        person.remove_roles = AsyncMock(side_effect=_remove)

    async def _settle(self, task):
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=self.WINDOW)
            return True
        except asyncio.TimeoutError:
            return False

    async def _refunded_role_op(self, name, role_id):
        """A refunded permanent-role operation with a pending rollback."""
        op = await TO.open_purchase(
            guild_id=GUILD, user_id=USER, item_id=8830, item_name=name,
            currency="balance", amount=100)
        await TO.update_purchase(op, status=TO.PURCHASE_REFUNDED, refunded=1)
        marker, _created = await TO._ensure_role_retry_marker(
            op_id=str(op), guild_id=GUILD, user_id=USER, item_name=name,
            role_id=int(role_id), item_id=8830, category=None)
        spec = {"guild_id": GUILD, "user_id": USER, "item_id": 8830,
                "item_name": name, "internal_type": "role",
                "role_id": int(role_id), "role_added": True,
                "inventory_rolled_back": True, "equip_reconciled": True,
                "role_reconciled": False, "retry_entry_key": marker,
                "delivered_inventory": self._role_snapshot(role_id)}
        await TO.record_pending_delivery_rollback(op, spec, bot=None)
        TO._PENDING_DELIVERY_ROLLBACKS.clear()
        return op, spec

    async def test_late_compensation_keeps_the_role_a_rebuy_just_equipped(self):
        """The compensation removal must not strip the rebuy's role."""
        role, person, bot = self._world(9701)
        op, spec = await self._refunded_role_op("LateComp", 9701)
        seen = {}

        async def gate(kind, target):
            if kind != "remove":
                return
            seen["grant"] = asyncio.create_task(TO.grant_timed_product(
                bot, GUILD, USER, item_name="LateCompRebuy", duration_hours=5,
                item_type="temp_role", role_id=9701, source="shop"))
            seen["ran_in_window"] = await self._settle(seen["grant"])

        self._faithful(person, gate)
        result = await TO.compensate_late_delivery(op, dict(spec), bot=bot)
        granted = await seen["grant"]

        slot = rows("SELECT item_name, entry_key, role_id FROM equipped_roles")
        self.assertTrue(granted["success"], granted)
        self.assertTrue(result["complete"], result)
        self.assertEqual(len(slot), 1, f"expected one slot row, got {slot}")
        self.assertEqual(slot[0][1], granted["entry_key"],
                         "the slot must name the holding the rebuy created")
        self.assertIn(role, person.roles,
                      "the late compensation stripped the role the live "
                      "holding needs")
        self.assertFalse(
            seen["ran_in_window"],
            "the rebuy ran to completion inside the compensation's removal")


class CrossSystemRoleOwnershipTests(unittest.IsolatedAsyncioTestCase):
    """A role ID may be configured by a system AND owned through the Shop.

    The supported policy is that the overlap is allowed, so each system removers
    must retire only its OWN entitlement: while an independent Shop grant still
    justifies the role, the Discord role stays worn and nothing about the
    system's own state is rewritten to pretend it was removed.

    Every case runs the real remover twice - with and without that independent
    ownership - so the safeguard cannot be satisfied by neutering the removal.
    """

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("equipped_roles", "inventory_items", "timed_holdings",
                      "temp_roles", "level_reward_claims", "leveling_rewards",
                      "prestige_roles", "reaction_roles", "boost_color_roles",
                      "shop_purchase_operations"):
            execute(f"DELETE FROM {table}")
        from utils.level_claims import ensure_tables
        await ensure_tables()

    # ── fixtures ────────────────────────────────────────────────────────

    class _Role(SimpleNamespace):
        """`role_stub` equivalent that is hashable, like a real discord.Role."""

        __hash__ = object.__hash__

    def _world(self, role_ids, worn):
        roles = {rid: self._Role(id=rid, name=f"SysRole{rid}", position=1,
                                 mention=f"<@&{rid}>") for rid in role_ids}
        person = member()
        person.roles = [roles[rid] for rid in worn]
        person.add_roles = AsyncMock(side_effect=lambda r, reason=None:
                                     person.roles.append(r)
                                     if r not in person.roles else None)
        person.remove_roles = AsyncMock(
            side_effect=lambda r, reason=None: person.roles.remove(r)
            if r in person.roles else None)
        guild = SimpleNamespace(
            id=GUILD, owner_id=99,
            me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
            get_role=lambda rid: roles.get(int(rid)),
            get_member=lambda uid: person if uid == person.id else None,
            fetch_member=AsyncMock(return_value=person),  # fresh Discord read
        )
        person.guild = guild
        bot = SimpleNamespace(
            get_guild=lambda gid: guild if gid == GUILD else None)
        return person, guild, bot, roles

    async def _shop_owns(self, role_id, name="OwnedThroughShop"):
        """Independent ownership: a live timed holding of the same role."""
        holding_id = await TO.grant_timed_holding(
            GUILD, USER, name, expires_at=iso_in(5), item_type="temp_role",
            metadata={"role_id": int(role_id)}, role_id=int(role_id),
            source="shop")
        await EE.record_equipped(GUILD, USER, name, role_id=int(role_id),
                                 entry_key=f"h:{holding_id}")
        return f"h:{holding_id}"

    def _slot(self):
        found = rows("SELECT item_name, entry_key, role_id FROM equipped_roles")
        return found[0] if found else None

    def _claim(self, level, role_id, ref="member"):
        execute("INSERT INTO level_reward_claims (guild_id,user_id,reward_level,"
                "reward_ref,track,status,payload_json,created_at) VALUES "
                "(?,?,?,?,'role','fulfilled',?,CURRENT_TIMESTAMP)",
                (GUILD, USER, level, ref, json.dumps({"role_id": int(role_id)})))

    # ── 1: superseded Level reward role ─────────────────────────────────

    async def test_1_superseded_level_role_is_kept_while_shop_owned(self):
        from utils.level_claims import enforce_role_progression
        person, guild, _bot, roles = self._world([6501, 6502], worn=[6501, 6502])
        self._claim(5, 6501)
        self._claim(10, 6502)
        await self._shop_owns(6501)
        preserved = []
        removed = await enforce_role_progression(
            person, GUILD, USER, 10, 6502, failures=[], preserved=preserved)
        self.assertIn(roles[6501], person.roles,
                      "a Shop-owned role was removed from the member")
        self.assertEqual(removed, [], "a Shop-owned role was reported removed")
        self.assertEqual(preserved, [6501], "the skip was not reported")
        self.assertEqual(self._slot()[1], "h:1")

    async def test_1_superseded_level_role_is_removed_without_shop_ownership(self):
        from utils.level_claims import enforce_role_progression
        person, guild, _bot, roles = self._world([6501, 6502], worn=[6501, 6502])
        self._claim(5, 6501)
        self._claim(10, 6502)
        preserved = []
        removed = await enforce_role_progression(
            person, GUILD, USER, 10, 6502, failures=[], preserved=preserved)
        self.assertEqual(removed, [6501])
        self.assertEqual(preserved, [])
        self.assertNotIn(roles[6501], person.roles)

    # ── 2: Booster-only Level role on a confirmed unboost ───────────────

    def _booster_claim(self, level, role_id):
        execute("INSERT INTO level_reward_claims (guild_id,user_id,reward_level,"
                "reward_ref,track,status,payload_json,created_at) VALUES "
                "(?,?,?,?,'role','fulfilled',?,CURRENT_TIMESTAMP)",
                (GUILD, USER, level, "booster:level",
                 json.dumps({"role_id": int(role_id)})))

    async def test_2_booster_only_level_role_is_kept_while_shop_owned(self):
        from utils.level_claims import strip_booster_roles
        person, guild, _bot, roles = self._world([6511], worn=[6511])
        self._booster_claim(5, 6511)
        await self._shop_owns(6511)
        result = await strip_booster_roles(person, GUILD, USER)
        self.assertIn(roles[6511], person.roles,
                      "an unboost revoked a Shop-owned role")
        self.assertEqual(result["removed"], [], str(result))
        self.assertEqual([r[0] for r in result.get("preserved") or []], [6511],
                         str(result))
        self.assertEqual(self._slot()[1], "h:1")

    async def test_2_booster_only_level_role_is_removed_without_shop_ownership(self):
        from utils.level_claims import strip_booster_roles
        person, guild, _bot, roles = self._world([6511], worn=[6511])
        self._booster_claim(5, 6511)
        result = await strip_booster_roles(person, GUILD, USER)
        self.assertEqual(result["removed"], [6511], str(result))
        self.assertEqual(result.get("preserved") or [], [])
        self.assertNotIn(roles[6511], person.roles)

    # ── 3: Prestige tier change ─────────────────────────────────────────

    def _prestige(self, tier, role_id):
        execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)",
                (GUILD, tier, role_id))

    async def test_3_old_prestige_tier_role_is_kept_while_shop_owned(self):
        from utils.prestige import sync_prestige_roles
        person, guild, bot, roles = self._world([6521, 6522], worn=[6521])
        self._prestige(1, 6521)
        self._prestige(2, 6522)
        await self._shop_owns(6521)
        with patch("utils.prestige.get_effective_prestige", AsyncMock(return_value=2)):
            await sync_prestige_roles(bot, guild, person, effective_tier=2)
        self.assertIn(roles[6521], person.roles,
                      "a Prestige tier change revoked a Shop-owned role")
        self.assertEqual(self._slot()[1], "h:1")

    async def test_3_old_prestige_tier_role_is_preserved_without_shop_ownership(self):
        """Policy A / PR #150: sync performs zero I–V role mutations.

        Equip and unequip through /inventory remain the only mutation path;
        a tier change must neither remove the worn role nor grant the new one.
        """
        from utils.prestige import sync_prestige_roles
        person, guild, bot, roles = self._world([6521, 6522], worn=[6521])
        self._prestige(1, 6521)
        self._prestige(2, 6522)
        with patch("utils.prestige.get_effective_prestige", AsyncMock(return_value=2)):
            out = await sync_prestige_roles(bot, guild, person, effective_tier=2)
        self.assertIn(roles[6521], person.roles,
                      "sync must preserve the worn tier role")
        self.assertNotIn(roles[6522], person.roles,
                         "sync must not auto-grant the effective tier's role")
        person.add_roles.assert_not_awaited()
        person.remove_roles.assert_not_awaited()
        self.assertEqual(
            (out["success"], out["preserved"], out["desired_role_id"],
             out["stale_roles"]),
            (True, True, None, []),
            "inventory-model sync reports preserved with no desired role")

    # ── 4: boost role removed on unboost ────────────────────────────────

    async def _unboost(self, person, guild, bot, role_id):
        from cogs.boost import Boost
        execute("INSERT INTO boost_config(guild_id,boost1_role_id) VALUES (?,?)", (GUILD, role_id))

        class _CogShim:
            _handle_unboost = Boost._handle_unboost

            def __init__(self, bot):
                self.bot = bot

        await Boost._handle_unboost(
            _CogShim(bot), guild, person, int(role_id), None,
            {"auto_remove_on_unboost": 1})

    async def test_4_boost_role_is_kept_while_shop_owned(self):
        person, guild, bot, roles = self._world([6531], worn=[6531])
        await self._shop_owns(6531)
        await self._unboost(person, guild, bot, 6531)
        self.assertIn(roles[6531], person.roles,
                      "an unboost revoked a Shop-owned role")
        self.assertEqual(self._slot()[1], "h:1")

    async def test_4_boost_role_is_removed_without_shop_ownership(self):
        person, guild, bot, roles = self._world([6531], worn=[6531])
        await self._unboost(person, guild, bot, 6531)
        self.assertNotIn(roles[6531], person.roles)

    # ── 4b: the self-picked Booster colour loop on unboost ──────────────

    async def _unboost_colour_only(self, person, guild, bot, colour_role_id):
        """Run the real unboost handler with ONLY the colour loop in play.

        `boost1_id`/`boost2_id` are None and no `booster_only` reaction role is
        configured, so the only role this call can remove is the one from
        `boost_color_roles` - the loop under test.
        """
        from cogs.boost import Boost
        execute("INSERT INTO boost_config(guild_id) VALUES (?)", (GUILD,))
        execute("INSERT INTO boost_color_roles (guild_id,role_id,role_name,"
                "requires_boost_level) VALUES (?,?,?,1)",
                (GUILD, int(colour_role_id), "Picked"))
        execute("DELETE FROM reaction_roles")
        out = io.StringIO()
        with redirect_stdout(out):
            await Boost._handle_unboost(
                SimpleNamespace(bot=bot), guild, person, None, None,
                {"auto_remove_on_unboost": 1})
        return out.getvalue()

    async def test_4b_boost_colour_is_kept_on_unboost_while_shop_owned(self):
        person, guild, bot, roles = self._world([6551], worn=[6551])
        key = await self._shop_owns(6551)
        log = await self._unboost_colour_only(person, guild, bot, 6551)
        # Behaviour first: the role and its durable ownership must survive.
        self.assertIn(roles[6551], person.roles,
                      "an unboost revoked a Shop-owned Booster colour role")
        self.assertEqual(self._slot()[1], key,
                         "the Shop holding no longer owns the equip slot")
        self.assertEqual(
            rows("SELECT COUNT(*) FROM timed_holdings WHERE role_id=?", (6551,)),
            [(1,)], "the independent holding was retired by the unboost")
        self.assertIn("Keeping colour role 6551", log,
                      f"the preservation was not reported: {log!r}")

    async def test_4b_boost_colour_is_removed_on_unboost_without_shop_ownership(self):
        person, guild, bot, roles = self._world([6551], worn=[6551])
        log = await self._unboost_colour_only(person, guild, bot, 6551)
        self.assertNotIn(roles[6551], person.roles,
                         "ordinary unboost cleanup stopped working")
        self.assertNotIn("Keeping colour role", log,
                         "the guard fired without independent ownership")
        self.assertEqual(rows("SELECT COUNT(*) FROM timed_holdings"), [(0,)],
                         "the control case created ownership records")

    # ── 5: /boostcolor switch ───────────────────────────────────────────

    async def _switch_colour(self, person, guild, bot, old_id, new_id):
        from cogs.boost import Boost
        execute("INSERT INTO boost_color_roles (guild_id,role_id,role_name,"
                "requires_boost_level) VALUES (?,?,?,1), (?,?,?,1)",
                (GUILD, old_id, "Old", GUILD, new_id, "New"))
        person.premium_since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        person.premium_subscription_count = 2
        itx = SimpleNamespace(
            user=person, guild=guild, client=bot,
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        cmd = Boost.boostcolor
        callback = getattr(cmd, "callback", cmd)
        await callback(SimpleNamespace(bot=bot), itx, str(new_id))
        return itx

    async def test_5_boostcolour_switch_keeps_a_shop_owned_colour(self):
        person, guild, bot, roles = self._world([6541, 6542], worn=[6541])
        await self._shop_owns(6541)
        itx = await self._switch_colour(person, guild, bot, 6541, 6542)
        self.assertIn(roles[6541], person.roles,
                      "switching colour revoked a Shop-owned colour role")
        self.assertIn(roles[6542], person.roles)
        self.assertEqual(self._slot()[1], "h:1")
        sent = itx.response.send_message.call_args
        self.assertIn("Kept", str(sent), "the skip was not reported to the member")

    async def test_5_boostcolour_switch_removes_the_old_colour_without_shop_ownership(self):
        person, guild, bot, roles = self._world([6541, 6542], worn=[6541])
        await self._switch_colour(person, guild, bot, 6541, 6542)
        self.assertNotIn(roles[6541], person.roles)
        self.assertIn(roles[6542], person.roles)


class UnequipWithSystemEntitlementTests(unittest.IsolatedAsyncioTestCase):
    """Unequipping a Shop entry must not strip a role a system still grants.

    `unequip_role` clears the equip SLOT (that is what the member asked for) but
    only calls `remove_roles` when `non_slot_role_entitlement` finds no other
    justification. These cases pin that down against real helper-backed state -
    a fulfilled Level claim, an effective Prestige tier and an active boost -
    rather than a mocked `protected=True`, which is what the earlier coverage
    used.
    """

    class _Role(SimpleNamespace):
        __hash__ = object.__hash__

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("equipped_roles", "inventory_items", "timed_holdings",
                      "temp_roles", "level_reward_claims", "prestige_roles",
                      "boost_config", "boost_color_roles",
                      "prestige_vi_activations"):
            execute(f"DELETE FROM {table}")
        from utils.level_claims import ensure_tables
        await ensure_tables()

    async def _equipped_shop_role(self, rid):
        role = self._Role(id=rid, name=f"Shop{rid}", position=1,
                          mention=f"<@&{rid}>")
        person = member()
        person.roles = [role]

        async def _add(target, reason=None):
            if target not in person.roles:
                person.roles.append(target)

        async def _remove(target, reason=None):
            person.roles = [r for r in person.roles if r.id != target.id]

        person.add_roles = AsyncMock(side_effect=_add)
        person.remove_roles = AsyncMock(side_effect=_remove)
        guild = SimpleNamespace(
            id=GUILD, owner_id=99,
            me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
            get_role=lambda r: role if int(r) == rid else None,
            get_member=lambda uid: person if uid == person.id else None,
            fetch_member=AsyncMock(return_value=person),  # fresh Discord read
        )
        person.guild = guild
        bot = SimpleNamespace(
            get_guild=lambda gid: guild if gid == GUILD else None)
        execute("INSERT INTO inventory_items (guild_id,user_id,item_name,"
                "item_type,quantity,metadata,source) VALUES (?,?,'ShopRole',"
                "'role',1,?,'shop')",
                (GUILD, USER, json.dumps({"role_id": rid})))
        inv_id = rows("SELECT id FROM inventory_items WHERE item_name='ShopRole'"
                      " AND guild_id=? AND user_id=?", (GUILD, USER))[0][0]
        key = f"i:{inv_id}"
        await EE.record_equipped(GUILD, USER, "ShopRole", role_id=rid,
                                 entry_key=key, role_added=True)
        return role, person, bot, key

    def _slot(self):
        found = rows("SELECT item_name, entry_key FROM equipped_roles")
        return found[0] if found else None

    async def _assert_preserved(self, rid):
        role, person, bot, key = await self._equipped_shop_role(rid)
        result = await EE.unequip_role(bot, GUILD, USER, "ShopRole",
                                       entry_key=key)
        self.assertTrue(result["success"], result)
        self.assertIn(role, person.roles,
                      "unequipping revoked a role a system still grants")
        # The slot is what the member asked to clear, and clearing it is
        # correct: the role stays worn on the strength of the OTHER grant.
        self.assertIsNone(self._slot(), "the equip slot was not cleared")
        return person

    async def test_unequip_keeps_a_role_a_fulfilled_level_claim_still_grants(self):
        execute("INSERT INTO level_reward_claims (guild_id,user_id,reward_level,"
                "reward_ref,track,status,payload_json,created_at) VALUES "
                "(?,?,5,'member','role','fulfilled',?,CURRENT_TIMESTAMP)",
                (GUILD, USER, json.dumps({"role_id": 7601})))
        await self._assert_preserved(7601)

    async def test_unequip_keeps_a_role_the_effective_prestige_tier_grants(self):
        execute("UPDATE levels SET prestige=3 WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        execute("INSERT INTO prestige_roles (guild_id,tier,role_id)"
                " VALUES (?,?,?)", (GUILD, 3, 7602))
        await self._assert_preserved(7602)

    async def test_unequip_keeps_a_role_an_active_boost_grants(self):
        execute("INSERT INTO boost_config (guild_id,boost1_role_id,enabled,"
                "auto_remove_on_unboost) VALUES (?,?,1,1)", (GUILD, 7603))
        role, person, bot, key = await self._equipped_shop_role(7603)
        # `member()` has premium_since set only when asked; an active boost is
        # what makes `boost1_role_id` an entitlement.
        person.premium_since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        person.premium_subscription_count = 1
        result = await EE.unequip_role(bot, GUILD, USER, "ShopRole",
                                       entry_key=key)
        self.assertTrue(result["success"], result)
        self.assertIn(role, person.roles,
                      "unequipping revoked an active booster's role")
        self.assertIsNone(self._slot())

    async def test_unequip_still_removes_the_role_with_no_other_entitlement(self):
        """The control: the preservation above must not be unconditional."""
        role, person, bot, key = await self._equipped_shop_role(7604)
        result = await EE.unequip_role(bot, GUILD, USER, "ShopRole",
                                       entry_key=key)
        self.assertTrue(result["success"], result)
        self.assertNotIn(role, person.roles,
                         "an entitling role was left worn for no reason")
        self.assertIsNone(self._slot())


class SystemToSystemRoleOwnershipTests(unittest.IsolatedAsyncioTestCase):
    """Overlap between two SYSTEMS, with no Shop ownership anywhere.

    The policy allows one role ID to be configured by several systems at once, so
    a remover must retire only its own grant. These cases pair each system-side
    remover with a *different* live system grant of the same role and assert the
    role survives; every case has a control with only the retiring grant, which
    must still be removed (that is what proves the check is not counting the
    entitlement being retired).
    """

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("equipped_roles", "inventory_items", "timed_holdings",
                      "temp_roles", "level_reward_claims", "leveling_rewards",
                      "prestige_roles", "prestige_config", "boost_config",
                      "boost_color_roles", "reaction_roles", "twitch_config",
                      "mvp_config", "mvp_scores", "mvp_history",
                      "mvp_cycle_state", "mvp_cycle_scores", "mvp_payouts"):
            execute(f"DELETE FROM {table}")
        from utils.level_claims import ensure_tables
        await ensure_tables()
        from utils import creator_notify_engine as engine
        await engine.ensure_tables()

    class _Role(SimpleNamespace):
        __hash__ = object.__hash__

    # ── fixtures ────────────────────────────────────────────────────────

    def _world(self, role_ids, worn):
        roles = {rid: self._Role(id=rid, name=f"SysRole{rid}", position=1,
                                 mention=f"<@&{rid}>") for rid in role_ids}
        person = member()
        person.roles = [roles[rid] for rid in worn]
        person.add_roles = AsyncMock(
            side_effect=lambda r, reason=None: person.roles.append(r)
            if r not in person.roles else None)
        person.remove_roles = AsyncMock(
            side_effect=lambda r, reason=None: person.roles.remove(r)
            if r in person.roles else None)
        guild = SimpleNamespace(
            id=GUILD, owner_id=99, members=[person],
            me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
            get_role=lambda rid: roles.get(int(rid)),
            get_member=lambda uid: person if uid == person.id else None,
            fetch_member=AsyncMock(return_value=person),  # fresh Discord read
        )
        person.guild = guild
        bot = SimpleNamespace(
            get_guild=lambda gid: guild if gid == GUILD else None)
        return person, guild, bot, roles

    def _claim(self, level, role_id, ref="member"):
        execute("INSERT INTO level_reward_claims (guild_id,user_id,reward_level,"
                "reward_ref,track,status,payload_json,created_at) VALUES "
                "(?,?,?,?,'role','fulfilled',?,CURRENT_TIMESTAMP)",
                (GUILD, USER, level, ref, json.dumps({"role_id": int(role_id)})))

    def _twitch_live(self, role_id, user_id=None):
        """A *live* Twitch watch that awards `role_id` to `user_id`."""
        return execute(
            "INSERT INTO twitch_config (guild_id, twitch_username,"
            " discord_channel_id, give_role_id, discord_user_id, is_live,"
            " enabled) VALUES (?,?,?,?,?,1,1)",
            (GUILD, "streamer", 4242, int(role_id), user_id or USER))

    def _slot(self):
        found = rows("SELECT item_name, entry_key, role_id FROM equipped_roles")
        return found[0] if found else None

    def _assert_no_shop_rows(self):
        """These cases must prove system-to-system overlap, not Shop ownership."""
        for table in ("timed_holdings", "temp_roles", "inventory_items"):
            self.assertEqual(rows(f"SELECT COUNT(*) FROM {table}"), [(0,)],
                             f"{table} is not empty: this case would not be "
                             f"system-to-system")

    # ── 1: Booster unboost vs a live Twitch grant ────────────────────────

    async def _unboost(self, person, guild, bot, role_id):
        from cogs.boost import Boost
        execute("INSERT INTO boost_config(guild_id,boost1_role_id) VALUES (?,?)", (GUILD, role_id))
        out = io.StringIO()
        with redirect_stdout(out):
            await Boost._handle_unboost(
                SimpleNamespace(bot=bot), guild, person, int(role_id), None,
                {"auto_remove_on_unboost": 1})
        return out.getvalue()

    async def test_1_boost_role_shared_with_a_live_twitch_session_survives(self):
        person, guild, bot, roles = self._world([9701], worn=[9701])
        self._twitch_live(9701)
        log = await self._unboost(person, guild, bot, 9701)
        self.assertIn(roles[9701], person.roles,
                      "an unboost revoked a role a live Twitch session grants")
        self.assertIn("Keeping role 9701", log,
                      f"the preservation was not reported: {log!r}")
        self._assert_no_shop_rows()

    async def test_1_boost_role_is_removed_when_boost_is_the_only_grant(self):
        person, guild, bot, roles = self._world([9701], worn=[9701])
        log = await self._unboost(person, guild, bot, 9701)
        self.assertNotIn(roles[9701], person.roles,
                         "ordinary unboost cleanup stopped working")
        self.assertNotIn("Keeping role 9701", log)

    # ── 2: Level progression vs a live Twitch grant ──────────────────────

    async def test_2_superseded_level_role_shared_with_a_live_twitch_session_is_kept(self):
        from utils.level_claims import enforce_role_progression
        person, _guild, _bot, roles = self._world([9702, 9703],
                                                  worn=[9702, 9703])
        self._claim(5, 9702)
        self._claim(10, 9703)
        self._twitch_live(9702)
        preserved = []
        removed = await enforce_role_progression(
            person, GUILD, USER, 10, 9703, failures=[], preserved=preserved)
        self.assertIn(roles[9702], person.roles,
                      "a superseded role a live Twitch session grants was removed")
        self.assertEqual(removed, [])
        self.assertEqual(preserved, [9702])
        self._assert_no_shop_rows()

    async def test_2_superseded_level_role_is_still_removed_when_level_is_the_only_grant(self):
        """The Level ledger holds the claim being superseded - it must not count."""
        from utils.level_claims import enforce_role_progression
        person, _guild, _bot, roles = self._world([9702, 9703],
                                                  worn=[9702, 9703])
        self._claim(5, 9702)
        self._claim(10, 9703)
        preserved = []
        removed = await enforce_role_progression(
            person, GUILD, USER, 10, 9703, failures=[], preserved=preserved)
        self.assertEqual(removed, [9702],
                         "Level counted its own superseded claim as another grant")
        self.assertEqual(preserved, [])
        self.assertNotIn(roles[9702], person.roles)

    # ── 3: Prestige tier change vs a live Twitch grant ───────────────────

    async def _sync_prestige(self, person, guild, bot):
        from utils.prestige import sync_prestige_roles
        out = io.StringIO()
        with redirect_stdout(out):
            result = await sync_prestige_roles(bot, guild, person)
        return out.getvalue(), result

    def _prestige_world(self):
        person, guild, bot, roles = self._world([9704, 9705], worn=[9704])
        execute("UPDATE levels SET prestige=2 WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)",
                (GUILD, 1, 9704))
        execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)",
                (GUILD, 2, 9705))
        return person, guild, bot, roles

    async def test_3_old_prestige_tier_role_shared_with_a_live_twitch_session_is_kept(self):
        person, guild, bot, roles = self._prestige_world()
        self._twitch_live(9704)
        log, out = await self._sync_prestige(person, guild, bot)
        self.assertIn(roles[9704], person.roles,
                      "a tier change must not touch a role a live Twitch session grants")
        self.assertNotIn(roles[9705], person.roles,
                         "sync must not auto-grant the new tier role")
        person.add_roles.assert_not_awaited()
        person.remove_roles.assert_not_awaited()
        self.assertEqual(
            (out["success"], out["preserved"], out["desired_role_id"],
             out["stale_roles"]),
            (True, True, None, []))
        self.assertNotIn("Keeping tier 1 role 9704", log,
                         "no removal is attempted, so nothing is reported kept")
        self._assert_no_shop_rows()

    async def test_3_old_prestige_tier_role_is_preserved_without_another_grant(self):
        person, guild, bot, roles = self._prestige_world()
        log, out = await self._sync_prestige(person, guild, bot)
        self.assertIn(roles[9704], person.roles,
                      "sync must preserve the stale tier role; "
                      "equip/unequip via /inventory is the only mutation path")
        self.assertNotIn(roles[9705], person.roles,
                         "sync must not auto-grant the effective tier role")
        person.add_roles.assert_not_awaited()
        person.remove_roles.assert_not_awaited()
        self.assertEqual(
            (out["success"], out["preserved"], out["desired_role_id"],
             out["stale_roles"]),
            (True, True, None, []))
        self.assertNotIn("Keeping tier 1 role 9704", log,
                         "no removal is attempted, so nothing is reported kept")
        self._assert_no_shop_rows()

    # ── 4: Booster-only Level role on a confirmed unboost vs Twitch ──────

    async def test_4_booster_only_level_role_shared_with_a_live_twitch_session_is_kept(self):
        from utils.level_claims import strip_booster_roles
        person, _guild, _bot, roles = self._world([9706], worn=[9706])
        self._claim(5, 9706, ref="booster:level")
        self._twitch_live(9706)
        result = await strip_booster_roles(person, GUILD, USER)
        self.assertIn(roles[9706], person.roles,
                      "an unboost revoked a role a live Twitch session grants")
        self.assertEqual(result["removed"], [], str(result))
        self.assertEqual([r[0] for r in result.get("preserved") or []], [9706],
                         str(result))
        self._assert_no_shop_rows()

    async def test_4_booster_only_level_role_is_still_removed_without_another_grant(self):
        from utils.level_claims import strip_booster_roles
        person, _guild, _bot, roles = self._world([9706], worn=[9706])
        self._claim(5, 9706, ref="booster:level")
        result = await strip_booster_roles(person, GUILD, USER)
        self.assertEqual([r for r in result["removed"]], [9706], str(result))
        self.assertNotIn(roles[9706], person.roles)

    # ── 5: one Twitch watch ending while another is still live ───────────

    def _twitch_config(self, role_id, is_live):
        return execute(
            "INSERT INTO twitch_config (guild_id, twitch_username,"
            " discord_channel_id, give_role_id, discord_user_id, is_live,"
            " enabled) VALUES (?,?,?,?,?,?,1)",
            (GUILD, "streamer", 4242, int(role_id), USER, 1 if is_live else 0))

    async def _stream_ends(self, guild, bot, person, cid, role_id):
        from cogs.twitch import Twitch
        out = io.StringIO()
        with redirect_stdout(out):
            await Twitch._go_offline(SimpleNamespace(bot=bot), guild, GUILD,
                                     cid, "streamer", int(role_id), person.id)
        return out.getvalue()

    async def test_5_ending_one_watch_keeps_the_role_while_another_is_live(self):
        person, guild, bot, roles = self._world([9707], worn=[9707])
        self._twitch_config(9707, is_live=True)          # another live watch
        ending = self._twitch_config(9707, is_live=False)  # this one ends
        log = await self._stream_ends(guild, bot, person, ending, 9707)
        self.assertIn(roles[9707], person.roles,
                      "ending one watch revoked a role another live watch grants")
        self.assertIn("Keeping Twitch live role 9707", log, f"{log!r}")

    async def test_5_ending_the_only_watch_removes_the_role(self):
        person, guild, bot, roles = self._world([9707], worn=[9707])
        ending = self._twitch_config(9707, is_live=False)
        log = await self._stream_ends(guild, bot, person, ending, 9707)
        self.assertNotIn(roles[9707], person.roles,
                         "ordinary stream-end cleanup stopped working")
        self.assertNotIn("Keeping Twitch live role", log)

    # ── 6: MVP rollover vs a live Twitch grant on the previous holder ────

    async def _rollover(self, guild, bot, role_id, winner, previous):
        from cogs.mvp import MVP
        guild.member_count = len(guild.members)
        now = datetime.now(timezone.utc)
        execute("INSERT INTO mvp_config (guild_id, mvp_role_id,"
                " announce_channel_id, cycle_hours, chat_word_weight,"
                " voice_minute_weight, enabled) VALUES (?,?,NULL,6,1.0,2.0,1)",
                (GUILD, int(role_id)))
        # MVP now ranks the OPEN CYCLE's own scores (mvp_cycle_*), not the
        # Cairo-day table: open a cycle that began 7h ago (6h long = due).
        _start = (now - timedelta(hours=7)).isoformat()
        execute("INSERT INTO mvp_cycle_state (guild_id, cycle_start, cycle_hours)"
                " VALUES (?,?,6)", (GUILD, _start))
        # A raw inherited aggregate with no first-key proof is held for
        # review. Exercise a payable cycle using the actual writer.
        from utils.mvp_engine import record_activity
        self.assertTrue(await record_activity(GUILD, winner.id, message_score=100,
                                              now=datetime.fromisoformat(_start)))
        execute("INSERT INTO mvp_history (guild_id, user_id, user_display_name,"
                " cycle_start, cycle_end, score) VALUES (?,?,?,?,?,?)",
                (GUILD, previous.id, "Previous",
                 (now - timedelta(hours=16)).isoformat(),
                 (now - timedelta(hours=10)).isoformat(), 55))
        bot.guilds = [guild]
        out = io.StringIO()
        with redirect_stdout(out):
            await MVP.mvp_cycle_task.coro(SimpleNamespace(bot=bot))
        return out.getvalue()

    def _mvp_world(self, rid):
        previous = member()
        previous.id = USER
        winner = member()
        winner.id = 424250
        role = self._Role(id=rid, name=f"SysRole{rid}", position=1,
                          mention=f"<@&{rid}>")
        previous.roles = [role]
        winner.roles = []
        for who in (previous, winner):
            who.add_roles = AsyncMock(side_effect=lambda r, reason=None, w=who:
                                      w.roles.append(r) if r not in w.roles else None)
            who.remove_roles = AsyncMock(side_effect=lambda r, reason=None, w=who:
                                         w.roles.remove(r) if r in w.roles else None)
        guild = SimpleNamespace(
            id=GUILD, owner_id=99, members=[previous, winner],
            me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
            get_role=lambda r: role if int(r) == rid else None,
            get_member=lambda uid: {previous.id: previous,
                                    winner.id: winner}.get(uid),
        )
        guild.fetch_member = AsyncMock(side_effect=guild.get_member)
        for who in (previous, winner):
            who.guild = guild
        bot = SimpleNamespace(get_guild=lambda gid: guild if gid == GUILD else None)
        return previous, winner, guild, bot, role

    async def test_6_rollover_excludes_previous_holder_and_identifies_twitch_conflict(self):
        previous, winner, guild, bot, role = self._mvp_world(9708)
        self._twitch_live(9708, user_id=previous.id)
        log = await self._rollover(guild, bot, 9708, winner, previous)
        self.assertIn(role, winner.roles, "the new MVP did not receive the role")
        self.assertNotIn(role, previous.roles)
        previous.remove_roles.assert_awaited_once()
        self.assertIn("role=9708 configuration conflict: Twitch", log, log)
        self.assertTrue(await TO.twitch_role_entitled(GUILD, previous.id, 9708))

    # ── 7: the check never counts the grant being retired ────────────────

    async def test_the_retiring_source_is_never_counted_against_itself(self):
        """Each source must be invisible to the caller retiring *that* source.

        This is the contract `role_removal_blocked(retiring=...)` exists for: the
        granting system is still configured for the role (the Level claim is still
        fulfilled, the Boost config still names it, the Prestige tier still lists
        it), so a blind "does any other source grant this?" would retain the role
        forever. Each source gets its own role, so the only other grant visible is
        the one deliberately being excluded.
        """
        person, _guild, _bot, _roles = self._world([9711, 9712, 9713], worn=[])
        self._claim(5, 9711)                       # Level only
        execute("INSERT INTO boost_config (guild_id, boost1_role_id, enabled,"
                " auto_remove_on_unboost) VALUES (?,?,1,1)", (GUILD, 9712))
        execute("UPDATE levels SET prestige=2 WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        execute("INSERT INTO prestige_roles (guild_id,tier,role_id)"
                " VALUES (?,?,?)", (GUILD, 2, 9713))
        person.premium_since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        person.premium_subscription_count = 1

        self.assertIsNone(
            await TO.role_removal_blocked(GUILD, USER, 9711, retiring="level",
                                          member=person),
            "Level counted its own fulfilled claim as another entitlement")
        self.assertIsNone(
            await TO.role_removal_blocked(GUILD, USER, 9712, retiring="booster",
                                          member=person),
            "Booster counted its own configured role as another entitlement")
        self.assertIsNone(
            await TO.role_removal_blocked(GUILD, USER, 9713, retiring="prestige",
                                          member=person),
            "Prestige counted its own tier role as another entitlement")

        # ... while each is still visible to a caller retiring something else:
        # the exclusion filters one source, it does not switch the check off.
        self.assertIn("fulfilled",
                      await TO.role_removal_blocked(GUILD, USER, 9711,
                                                    retiring="mvp", member=person))
        self.assertIn("Booster",
                      await TO.role_removal_blocked(GUILD, USER, 9712,
                                                    retiring="mvp", member=person))
        self.assertIn("Prestige",
                      await TO.role_removal_blocked(GUILD, USER, 9713,
                                                    retiring="mvp", member=person))

    async def test_an_unknown_retiring_source_fails_loudly(self):
        """A future caller must state what it retires; no silent Shop-only mode."""
        with self.assertRaises(ValueError):
            await TO.role_removal_blocked(GUILD, USER, 9712, retiring="nonsense")

    async def test_6_rollover_still_removes_the_role_from_a_previous_holder_with_no_other_grant(self):
        previous, winner, guild, bot, role = self._mvp_world(9708)
        log = await self._rollover(guild, bot, 9708, winner, previous)
        self.assertNotIn(role, previous.roles,
                         "ordinary rollover cleanup stopped working")
        self.assertNotIn("Keeping MVP role", log)
        self.assertIn(role, winner.roles)


class GrantLevelExclusionTests(unittest.IsolatedAsyncioTestCase):
    """`retiring=` must name the GRANT being retired, not a whole source family.

    A source can grant the same role more than once: the Level system has a
    normal and a Booster-only audience, the Booster system has a configured
    reward role and the member's self-picked colour, and one role ID may be
    configured at several Prestige tiers. Excluding the whole family hides the
    second, still-valid grant and lets a cleanup revoke it.
    """

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("equipped_roles", "inventory_items", "timed_holdings",
                      "temp_roles", "level_reward_claims", "leveling_rewards",
                      "prestige_roles", "prestige_config", "boost_config",
                      "boost_color_roles", "reaction_roles", "twitch_config",
                      "mvp_config", "mvp_scores", "mvp_history",
                      "mvp_cycle_state", "mvp_cycle_scores", "mvp_payouts"):
            execute(f"DELETE FROM {table}")
        from utils.level_claims import ensure_tables
        await ensure_tables()

    class _Role(SimpleNamespace):
        __hash__ = object.__hash__

    def _world(self, role_ids, worn):
        roles = {rid: self._Role(id=rid, name=f"SysRole{rid}", position=1,
                                 mention=f"<@&{rid}>") for rid in role_ids}
        person = member()
        person.roles = [roles[rid] for rid in worn]
        person.add_roles = AsyncMock(
            side_effect=lambda r, reason=None: person.roles.append(r)
            if r not in person.roles else None)
        person.remove_roles = AsyncMock(
            side_effect=lambda r, reason=None: person.roles.remove(r)
            if r in person.roles else None)
        guild = SimpleNamespace(
            id=GUILD, owner_id=99, members=[person],
            me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
            get_role=lambda rid: roles.get(int(rid)),
            get_member=lambda uid: person if uid == person.id else None,
            fetch_member=AsyncMock(return_value=person),  # fresh Discord read
        )
        person.guild = guild
        bot = SimpleNamespace(
            get_guild=lambda gid: guild if gid == GUILD else None)
        return person, guild, bot, roles

    def _claim(self, level, role_id, ref="member"):
        execute("INSERT INTO level_reward_claims (guild_id,user_id,reward_level,"
                "reward_ref,track,status,payload_json,created_at) VALUES "
                "(?,?,?,?,'role','fulfilled',?,CURRENT_TIMESTAMP)",
                (GUILD, USER, level, ref, json.dumps({"role_id": int(role_id)})))

    def _assert_no_shop_rows(self):
        for table in ("timed_holdings", "temp_roles", "inventory_items"):
            self.assertEqual(rows(f"SELECT COUNT(*) FROM {table}"), [(0,)],
                             f"{table} is not empty: this is not a same-source case")

    async def test_an_unknown_retiring_grant_fails_loudly(self):
        """A remover must name a real grant, never silently fall back to Shop-only."""
        from utils.timed_ownership import role_removal_blocked
        for bad in ("boost", "", (), ("level", "nonsense"), "prestige:abc"):
            with self.subTest(retiring=bad):
                with self.assertRaises(ValueError):
                    await role_removal_blocked(GUILD, USER, 9851, retiring=bad)

    # ── Unboost: the Booster family really is retired as a whole ─────────

    async def test_unboost_still_retires_a_role_only_a_booster_claim_grants(self):
        """Losing the boost retires the grant, it does not leak the role.

        The role is both a Booster-only reaction role and a fulfilled Booster
        Level claim. Once the member stops boosting, neither grant is valid, so
        keeping it "because another source still grants it" would be a leak.
        """
        from cogs.boost import Boost
        person, guild, bot, roles = self._world([9841], worn=[9841])
        execute("INSERT INTO boost_config(guild_id) VALUES (?)", (GUILD,))
        person.premium_since = None
        person.premium_subscription_count = 0
        self._claim(5, 9841, ref="booster:level")
        execute("INSERT INTO reaction_roles (guild_id, channel_id, message_id,"
                " button_label, role_id, booster_only) VALUES (?,?,?,?,?,1)",
                (GUILD, 1, 2, "Boost", 9841))

        class _CogShim:
            _handle_unboost = Boost._handle_unboost

            def __init__(self, bot):
                self.bot = bot

        await Boost._handle_unboost(_CogShim(bot), guild, person, None, None,
                                    {"auto_remove_on_unboost": 1})
        self.assertNotIn(roles[9841], person.roles,
                         "an unboost left a role whose only grants were Booster grants")
        self._assert_no_shop_rows()

    # ── Case A: normal Level audience vs a Booster-only claim ────────────

    async def test_a_normal_progression_keeps_a_role_a_booster_only_claim_still_grants(self):
        """`reconcile_role_progression` runs one pass per audience.

        The normal pass retires the superseded normal claim for this role. The
        Booster-only claim for the SAME role is a different grant and must keep
        it - the member is still boosting.
        """
        from utils.level_claims import enforce_role_progression
        person, _guild, _bot, roles = self._world([9801, 9802],
                                                  worn=[9801, 9802])
        person.premium_since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        person.premium_subscription_count = 1
        self._claim(5, 9801, ref="member")            # superseded normal claim
        self._claim(5, 9801, ref="booster:level")     # still-valid booster claim
        self._claim(10, 9802, ref="member")           # the new top role
        preserved = []
        removed = await enforce_role_progression(
            person, GUILD, USER, 10, 9802, failures=[], preserved=preserved)
        self.assertIn(roles[9801], person.roles,
                      "the normal pass revoked a role the Booster-only claim grants")
        self.assertEqual(removed, [], f"reported removed: {removed}")
        self.assertEqual(preserved, [9801], f"the skip was not reported: {preserved}")
        self._assert_no_shop_rows()

    async def test_a_normal_progression_still_removes_a_role_with_no_other_grant(self):
        """Control: the normal claim alone must still be superseded."""
        from utils.level_claims import enforce_role_progression
        person, _guild, _bot, roles = self._world([9801, 9802],
                                                  worn=[9801, 9802])
        person.premium_since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self._claim(5, 9801, ref="member")
        self._claim(10, 9802, ref="member")
        preserved = []
        removed = await enforce_role_progression(
            person, GUILD, USER, 10, 9802, failures=[], preserved=preserved)
        self.assertEqual(removed, [9801],
                         "the normal pass stopped retiring its own claim")
        self.assertEqual(preserved, [])
        self.assertNotIn(roles[9801], person.roles)

    async def test_a_booster_pass_keeps_a_role_a_normal_claim_still_grants(self):
        """And symmetrically: the Booster pass must not retire the normal grant."""
        from utils.level_claims import enforce_role_progression
        person, _guild, _bot, roles = self._world([9811, 9812],
                                                  worn=[9811, 9812])
        person.premium_since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        person.premium_subscription_count = 1
        self._claim(5, 9811, ref="booster:level")     # superseded booster claim
        self._claim(5, 9811, ref="member")            # still-valid normal claim
        self._claim(10, 9812, ref="booster:level")
        preserved = []
        removed = await enforce_role_progression(
            person, GUILD, USER, 10, 9812, failures=[], preserved=preserved,
            booster=True)
        self.assertIn(roles[9811], person.roles,
                      "the Booster pass revoked a role the normal claim grants")
        self.assertEqual(removed, [])
        self.assertEqual(preserved, [9811])

    async def test_a_booster_pass_still_removes_a_role_with_no_other_grant(self):
        from utils.level_claims import enforce_role_progression
        person, _guild, _bot, roles = self._world([9811, 9812],
                                                  worn=[9811, 9812])
        person.premium_since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self._claim(5, 9811, ref="booster:level")
        self._claim(10, 9812, ref="booster:level")
        preserved = []
        removed = await enforce_role_progression(
            person, GUILD, USER, 10, 9812, failures=[], preserved=preserved,
            booster=True)
        self.assertEqual(removed, [9811])
        self.assertEqual(preserved, [])
        self.assertNotIn(roles[9811], person.roles)

    # ── Case B: /boostcolor vs the configured boost1 reward role ─────────

    async def _switch_colour(self, person, guild, bot, old_id, new_id):
        from cogs.boost import Boost
        execute("INSERT INTO boost_color_roles (guild_id,role_id,role_name,"
                "requires_boost_level) VALUES (?,?,?,1), (?,?,?,1)",
                (GUILD, old_id, "Old", GUILD, new_id, "New"))
        person.premium_since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        person.premium_subscription_count = 2
        itx = SimpleNamespace(
            user=person, guild=guild, client=bot,
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        cmd = Boost.boostcolor
        callback = getattr(cmd, "callback", cmd)
        await callback(SimpleNamespace(bot=bot), itx, str(new_id))
        return itx

    async def test_b_colour_switch_keeps_a_role_the_boost1_reward_still_grants(self):
        """The colour grant is retired; the configured reward grant is not."""
        person, guild, bot, roles = self._world([9821, 9822], worn=[9821])
        execute("INSERT INTO boost_config (guild_id, boost1_role_id, enabled,"
                " auto_remove_on_unboost) VALUES (?,?,1,1)", (GUILD, 9821))
        itx = await self._switch_colour(person, guild, bot, 9821, 9822)
        self.assertIn(roles[9821], person.roles,
                      "a colour switch revoked the configured boost1 reward role")
        self.assertIn(roles[9822], person.roles, "the new colour was not granted")
        sent = itx.response.send_message.call_args
        self.assertIn("Kept", str(sent), "the skip was not reported to the member")
        self._assert_no_shop_rows()

    async def test_b_colour_switch_still_removes_an_obsolete_colour(self):
        """Control: no configured reward role, so the old colour goes."""
        person, guild, bot, roles = self._world([9821, 9822], worn=[9821])
        await self._switch_colour(person, guild, bot, 9821, 9822)
        self.assertNotIn(roles[9821], person.roles,
                         "ordinary colour switching stopped removing the old colour")
        self.assertIn(roles[9822], person.roles)

    # ── Prestige: the same role at a stale AND the effective tier ────────

    def _prestige_world(self, rid):
        person, guild, bot, roles = self._world([rid, 9832], worn=[rid])
        execute("UPDATE levels SET prestige=2 WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)",
                (GUILD, 1, rid))          # stale tier, same role id
        execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)",
                (GUILD, 2, rid))          # effective tier, same role id
        return person, guild, bot, roles

    async def _sync_prestige(self, person, guild, bot):
        from utils.prestige import sync_prestige_roles
        out = io.StringIO()
        with redirect_stdout(out):
            result = await sync_prestige_roles(bot, guild, person)
        return out.getvalue(), result

    async def test_prestige_switch_keeps_a_role_mapped_to_both_tiers(self):
        """Assigning one role ID to two tiers must not delete it on a tier change."""
        person, guild, bot, roles = self._prestige_world(9831)
        log, out = await self._sync_prestige(person, guild, bot)
        self.assertIn(roles[9831], person.roles,
                      "sync must not revoke a role both tier mappings share")
        person.add_roles.assert_not_awaited()
        person.remove_roles.assert_not_awaited()
        self.assertEqual(
            (out["success"], out["preserved"], out["desired_role_id"]),
            (True, True, None))
        self.assertNotIn("Keeping tier 1 role 9831", log,
                         "no removal is attempted, so nothing is reported kept")
        self._assert_no_shop_rows()

    async def test_prestige_switch_preserves_a_role_only_the_stale_tier_maps(self):
        person, guild, bot, roles = self._world([9833, 9834], worn=[9833])
        execute("UPDATE levels SET prestige=2 WHERE guild_id=? AND user_id=?",
                (GUILD, USER))
        execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)",
                (GUILD, 1, 9833))
        execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)",
                (GUILD, 2, 9834))
        log, out = await self._sync_prestige(person, guild, bot)
        self.assertIn(roles[9833], person.roles,
                      "sync must preserve the stale tier role; "
                      "equip/unequip via /inventory is the only mutation path")
        self.assertNotIn(roles[9834], person.roles,
                         "sync must not auto-grant the effective tier role")
        person.add_roles.assert_not_awaited()
        person.remove_roles.assert_not_awaited()
        self.assertEqual(
            (out["success"], out["preserved"], out["desired_role_id"],
             out["stale_roles"]),
            (True, True, None, []))
        self.assertNotIn("Keeping tier 1 role 9833", log,
                         "no removal is attempted, so nothing is reported kept")
        self._assert_no_shop_rows()


class BoosterColourSelectionTests(unittest.IsolatedAsyncioTestCase):
    """Being ELIGIBLE for a colour is not the same as having SELECTED it.

    `/boostcolor` is single-select: it adds the picked colour and swaps out any
    other configured colour role the member holds. Nothing records the pick -
    `boost_color_roles` is guild configuration only, and the worn role list is
    the only evidence - while `booster_role_entitlements()["color"]` reports
    every configured colour the member's boost level qualifies for.

    The class pins the selection semantics (they are what makes eligibility
    different from a grant), the two correct outcomes, and the one gap they
    leave open; see `test_known_gap_...`.
    """

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("equipped_roles", "inventory_items", "timed_holdings",
                      "temp_roles", "level_reward_claims", "leveling_rewards",
                      "prestige_roles", "prestige_config", "boost_config",
                      "boost_color_roles", "reaction_roles", "twitch_config",
                      "mvp_config", "mvp_scores", "mvp_history",
                      "mvp_cycle_state", "mvp_cycle_scores", "mvp_payouts"):
            execute(f"DELETE FROM {table}")
        from utils.level_claims import ensure_tables
        await ensure_tables()

    class _Role(SimpleNamespace):
        __hash__ = object.__hash__

    def _world(self, role_ids, worn):
        roles = {rid: self._Role(id=rid, name=f"SysRole{rid}", position=1,
                                 mention=f"<@&{rid}>") for rid in role_ids}
        person = member()
        person.roles = [roles[rid] for rid in worn]
        person.premium_since = datetime(2026, 1, 1, tzinfo=timezone.utc)
        person.premium_subscription_count = 2

        async def _add(*new_roles, reason=None):
            for r in new_roles:
                if r not in person.roles:
                    person.roles.append(r)

        async def _remove(*gone, reason=None):
            for r in gone:
                if r in person.roles:
                    person.roles.remove(r)

        person.add_roles = AsyncMock(side_effect=_add)
        person.remove_roles = AsyncMock(side_effect=_remove)
        guild = SimpleNamespace(
            id=GUILD, owner_id=99, members=[person],
            me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
            get_role=lambda rid: roles.get(int(rid)),
            get_member=lambda uid: person if uid == person.id else None,
            fetch_member=AsyncMock(return_value=person),  # fresh Discord read
        )
        person.guild = guild
        bot = SimpleNamespace(get_guild=lambda gid: guild if gid == GUILD else None)
        return person, guild, bot, roles

    def _claim(self, level, role_id, ref="member"):
        execute("INSERT INTO level_reward_claims (guild_id,user_id,reward_level,"
                "reward_ref,track,status,payload_json,created_at) VALUES "
                "(?,?,?,?,'role','fulfilled',?,CURRENT_TIMESTAMP)",
                (GUILD, USER, level, ref, json.dumps({"role_id": int(role_id)})))

    def _colour(self, role_id, requires=2):
        execute("INSERT INTO boost_color_roles (guild_id,role_id,role_name,"
                "requires_boost_level) VALUES (?,?,?,?)",
                (GUILD, int(role_id), f"Colour{role_id}", requires))

    def _assert_no_shop_rows(self):
        for table in ("timed_holdings", "temp_roles", "inventory_items"):
            self.assertEqual(rows(f"SELECT COUNT(*) FROM {table}"), [(0,)],
                             f"{table} is not empty: this is not a colour-vs-Level case")

    async def _pick_colour(self, person, guild, bot, role_id):
        from cogs.boost import Boost
        itx = SimpleNamespace(
            user=person, guild=guild, client=bot,
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        callback = getattr(Boost.boostcolor, "callback", Boost.boostcolor)
        await callback(SimpleNamespace(bot=bot), itx, str(role_id))
        return itx

    async def _progress(self, person, new_level, new_role_id):
        """Run the real Level progression pass and return (removed, preserved, log)."""
        from utils.level_claims import enforce_role_progression
        out = io.StringIO()
        preserved = []
        with redirect_stdout(out):
            removed = await enforce_role_progression(
                person, GUILD, USER, new_level, new_role_id,
                failures=[], preserved=preserved)
        return removed, preserved, out.getvalue()

    # ── The selection semantics that make eligibility ≠ grant ────────────

    async def test_boostcolor_keeps_exactly_one_configured_colour(self):
        """Picking B takes A off: at most one configured colour is ever selected."""
        person, guild, bot, roles = self._world([9881, 9882], worn=[9881])
        self._colour(9881)
        self._colour(9882)
        await self._pick_colour(person, guild, bot, 9882)
        self.assertIn(roles[9882], person.roles, "the picked colour was not granted")
        self.assertNotIn(roles[9881], person.roles,
                         "single-select stopped swapping the previous colour out")
        self._assert_no_shop_rows()

    # ── Correct outcomes ─────────────────────────────────────────────────

    async def test_selected_colour_is_preserved_by_level_progression(self):
        """Control: the colour actually worn as the selection keeps its role."""
        person, _guild, _bot, roles = self._world([9881, 9883], worn=[9881])
        self._colour(9881)
        self._colour(9882)                      # eligible too, but not selected
        self._claim(5, 9881)                    # superseded Level claim, same role
        self._claim(10, 9883)                   # the new top role
        removed, preserved, log = await self._progress(person, 10, 9883)
        self.assertIn(roles[9881], person.roles,
                      "a colour switch revoked the selected colour")
        self.assertEqual(removed, [])
        self.assertEqual(preserved, [9881])
        self.assertIn("still an active self-picked Booster colour", log)
        self._assert_no_shop_rows()

    async def test_a_colour_that_is_not_configured_does_not_block_removal(self):
        """Control: with only colour A configured, an obsolete role B still goes."""
        person, _guild, _bot, roles = self._world([9882, 9883], worn=[9882])
        self._colour(9881)
        self._claim(5, 9882)
        self._claim(10, 9883)
        removed, preserved, _log = await self._progress(person, 10, 9883)
        self.assertNotIn(roles[9882], person.roles)
        self.assertEqual(removed, [9882])
        self.assertEqual(preserved, [])
        self._assert_no_shop_rows()

    # ── The gap this documents, and why it is not fixed here ─────────────

    async def test_known_gap_unselected_eligible_colour_blocks_level_removal(self):
        """KNOWN GAP - this asserts today's behaviour, not the desired one.

        The member selected colour A (they wear it) and also wears colour B,
        which only the superseded Level claim granted. Nothing records the
        selection - `boost_color_roles` has no per-member row and the picker
        writes no state - so once both colours are worn the data cannot say
        which one was picked. `booster_role_entitlements()` reports every
        eligible configured colour, so the obsolete Level grant for B is never
        retired and the role stays on the member until they pick any colour
        again (the picker then takes B off, because no other source grants it)
        or lose the boost.

        When the selected colour is persisted, this expectation must FLIP to
        `removed == [9882]`: that is the point of keeping it here.
        """
        person, _guild, _bot, roles = self._world([9881, 9882, 9883],
                                                  worn=[9881, 9882])
        self._colour(9881)
        self._colour(9882)
        self._claim(5, 9882)                    # superseded, and also colour B
        self._claim(10, 9883)
        removed, preserved, log = await self._progress(person, 10, 9883)
        self.assertIn(roles[9882], person.roles,
                      "the premise changed: B is no longer blocked")
        self.assertEqual(removed, [])
        self.assertEqual(preserved, [9882])
        self.assertIn("Keeping superseded role 9882", log)
        self.assertIn("still an active self-picked Booster colour", log)
        self._assert_no_shop_rows()


class TwitchAndMvpRoleOwnershipTests(unittest.IsolatedAsyncioTestCase):
    """The two remaining live role removers, checked in BOTH directions.

    Twitch's live role and the MVP role can overlap Shop mappings. Twitch
    retires only its own grant. The configured MVP role is exclusive: the
    rollover reports a conflict and removes nonwinners without destroying
    their Shop ownership. Shop unequip respects both live grants.

    Every case drives the real production entry point: `Twitch._go_offline`,
    `MVP.mvp_cycle_task.coro(...)` and `equip_engine.unequip_role`.
    """

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("equipped_roles", "inventory_items", "timed_holdings",
                      "temp_roles", "level_reward_claims", "prestige_roles",
                      "boost_config", "boost_color_roles", "twitch_config",
                      "mvp_config", "mvp_scores", "mvp_history",
                      "mvp_cycle_state", "mvp_cycle_scores", "mvp_payouts",
                      "reaction_roles"):
            execute(f"DELETE FROM {table}")
        from utils.level_claims import ensure_tables
        await ensure_tables()
        from utils import creator_notify_engine as engine
        await engine.ensure_tables()

    class _Role(SimpleNamespace):
        __hash__ = object.__hash__

    def _person(self, rid, worn=True):
        who = member()
        role = self._Role(id=rid, name=f"Shared{rid}", position=1,
                          mention=f"<@&{rid}>")
        who.roles = [role] if worn else []
        who.add_roles = AsyncMock(
            side_effect=lambda r, reason=None: who.roles.append(r)
            if r not in who.roles else None)
        who.remove_roles = AsyncMock(
            side_effect=lambda r, reason=None: who.roles.remove(r)
            if r in who.roles else None)
        return who, role

    def _guild(self, rid, *people):
        role = next(iter(people))[1]
        roles = {rid: role}
        g = SimpleNamespace(
            id=GUILD, owner_id=99, members=[p for p, _ in people],
            me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
            get_role=lambda r: roles.get(int(r)),
            get_member=lambda uid: next((p for p, _ in people
                                         if p.id == uid), None),
            fetch_member=AsyncMock(side_effect=lambda uid: next(
                (p for p, _ in people if p.id == uid), None)),
            get_channel=lambda cid: None,
        )
        for p, _ in people:
            p.guild = g
        bot = SimpleNamespace(get_guild=lambda gid: g if gid == GUILD else None)
        return g, bot

    async def _shop_owns(self, rid, name="OwnedThroughShop"):
        """A live Shop holding of the very same role, equipped in the slot."""
        holding_id = await TO.grant_timed_holding(
            GUILD, USER, name, expires_at=iso_in(5), item_type="temp_role",
            metadata={"role_id": int(rid)}, role_id=int(rid), source="shop")
        key = f"h:{holding_id}"
        await EE.record_equipped(GUILD, USER, name, role_id=int(rid),
                                 entry_key=key, role_added=True)
        return key

    def _slot(self):
        found = rows("SELECT item_name, entry_key, role_id FROM equipped_roles")
        return found[0] if found else None

    # ── Twitch, direction 1: the stream ends ─────────────────────────────

    async def _stream_ends(self, guild, bot, who, role_id, live=False):
        from cogs.twitch import Twitch
        cid = execute(
            "INSERT INTO twitch_config (guild_id, twitch_username,"
            " discord_channel_id, give_role_id, discord_user_id, is_live,"
            " enabled) VALUES (?,?,?,?,?,?,1)",
            (GUILD, "streamer", 4242, int(role_id), who.id, 1 if live else 0))
        out = io.StringIO()
        with redirect_stdout(out):
            await Twitch._go_offline(SimpleNamespace(bot=bot), guild, GUILD,
                                     cid, "streamer", int(role_id), who.id)
        return out.getvalue()

    async def test_twitch_stream_end_keeps_a_shop_owned_role(self):
        who, role = self._person(9611)
        guild, bot = self._guild(9611, (who, role))
        key = await self._shop_owns(9611)
        log = await self._stream_ends(guild, bot, who, 9611)
        self.assertIn(role, who.roles,
                      "the stream ending revoked a Shop-owned role")
        self.assertEqual(self._slot()[1], key,
                         "the Shop holding no longer owns the equip slot")
        self.assertEqual(
            rows("SELECT COUNT(*) FROM timed_holdings WHERE role_id=?", (9611,)),
            [(1,)], "the independent holding was retired by the stream ending")
        self.assertIn("Keeping Twitch live role 9611", log,
                      f"the preservation was not reported: {log!r}")

    async def test_twitch_stream_end_removes_the_role_without_shop_ownership(self):
        who, role = self._person(9612)
        guild, bot = self._guild(9612, (who, role))
        log = await self._stream_ends(guild, bot, who, 9612)
        self.assertNotIn(role, who.roles,
                         "ordinary stream-end cleanup stopped working")
        self.assertNotIn("Keeping Twitch live role", log,
                         "the guard fired without independent ownership")

    # ── Twitch, direction 2: the Shop copy is unequipped while live ──────

    async def _unequip_shop_role(self, guild, bot, rid, key, name="OwnedThroughShop"):
        return await EE.unequip_role(bot, GUILD, USER, name, entry_key=key)

    async def test_twitch_live_session_keeps_the_role_when_the_shop_grant_is_unequipped(self):
        who, role = self._person(9613)
        guild, bot = self._guild(9613, (who, role))
        key = await self._shop_owns(9613)
        execute("INSERT INTO twitch_config (guild_id, twitch_username,"
                " discord_channel_id, give_role_id, discord_user_id, is_live,"
                " enabled) VALUES (?,?,?,?,?,1,1)",
                (GUILD, "streamer", 4242, 9613, who.id))
        result = await self._unequip_shop_role(guild, bot, 9613, key)
        self.assertTrue(result["success"], result)
        self.assertIn(role, who.roles,
                      "unequipping revoked a role the live session still grants")
        self.assertIsNone(self._slot(), "the equip slot was not cleared")

    async def test_twitch_role_is_removed_on_unequip_once_the_stream_has_ended(self):
        who, role = self._person(9614)
        guild, bot = self._guild(9614, (who, role))
        key = await self._shop_owns(9614)
        execute("INSERT INTO twitch_config (guild_id, twitch_username,"
                " discord_channel_id, give_role_id, discord_user_id, is_live,"
                " enabled) VALUES (?,?,?,?,?,0,1)",
                (GUILD, "streamer", 4242, 9614, who.id))
        result = await self._unequip_shop_role(guild, bot, 9614, key)
        self.assertTrue(result["success"], result)
        self.assertNotIn(role, who.roles,
                         "an ended stream still protected the role")
        self.assertIsNone(self._slot())

    # ── MVP, direction 1: rollover removes the role from old holders ─────

    async def _rollover(self, guild, bot, role_id, winner, previous):
        from cogs.mvp import MVP
        guild.member_count = len(guild.members)
        now = datetime.now(timezone.utc)
        execute("INSERT INTO mvp_config (guild_id, mvp_role_id,"
                " announce_channel_id, cycle_hours, chat_word_weight,"
                " voice_minute_weight, enabled) VALUES (?,?,NULL,6,1.0,2.0,1)",
                (GUILD, int(role_id)))
        # MVP now ranks the OPEN CYCLE's own scores (mvp_cycle_*), not the
        # Cairo-day table: open a cycle that began 7h ago (6h long = due).
        _start = (now - timedelta(hours=7)).isoformat()
        execute("INSERT INTO mvp_cycle_state (guild_id, cycle_start, cycle_hours)"
                " VALUES (?,?,6)", (GUILD, _start))
        # A raw inherited aggregate with no first-key proof is held for
        # review. Exercise a payable cycle using the actual writer.
        from utils.mvp_engine import record_activity
        self.assertTrue(await record_activity(GUILD, winner.id, message_score=100,
                                              now=datetime.fromisoformat(_start)))
        execute("INSERT INTO mvp_history (guild_id, user_id, user_display_name,"
                " cycle_start, cycle_end, score) VALUES (?,?,?,?,?,?)",
                (GUILD, previous.id, "Previous",
                 (now - timedelta(hours=16)).isoformat(),
                 (now - timedelta(hours=10)).isoformat(), 55))
        bot.guilds = [guild]
        out = io.StringIO()
        with redirect_stdout(out):
            await MVP.mvp_cycle_task.coro(SimpleNamespace(bot=bot))
        return out.getvalue(), now

    async def test_mvp_rollover_removes_role_but_preserves_shop_ownership(self):
        previous, role = self._person(9621)
        winner, _ = self._person(9621, worn=False)
        winner.id = 424242
        guild, bot = self._guild(9621, (previous, role), (winner, role))
        key = await self._shop_owns(9621)
        log, _ = await self._rollover(guild, bot, 9621, winner, previous)
        # The rollover really ran: the new winner was crowned and given the role.
        self.assertEqual(
            rows("SELECT user_id FROM mvp_history WHERE guild_id=?", (GUILD,))[-1][0],
            winner.id, "the rollover did not run")
        self.assertIn(role, winner.roles, "the new MVP did not receive the role")
        self.assertNotIn(role, previous.roles)
        previous.remove_roles.assert_awaited_once()
        self.assertTrue(rows("SELECT 1 FROM timed_holdings WHERE guild_id=? AND user_id=? AND role_id=9621",
                             (GUILD, previous.id)))
        self.assertEqual(self._slot()[1], key,
                         "the Shop holding no longer owns the equip slot")
        self.assertIn("role=9621 configuration conflict: Shop/equip", log, log)

    async def test_mvp_rollover_removes_the_role_from_a_previous_holder_without_ownership(self):
        previous, role = self._person(9622)
        winner, _ = self._person(9622, worn=False)
        winner.id = 424243
        guild, bot = self._guild(9622, (previous, role), (winner, role))
        log, _ = await self._rollover(guild, bot, 9622, winner, previous)
        self.assertNotIn(role, previous.roles,
                         "ordinary rollover cleanup stopped working")
        self.assertNotIn("Keeping MVP role", log,
                         "the guard fired without independent ownership")
        self.assertIn(role, winner.roles, "the new MVP did not receive the role")

    # ── MVP, direction 2: the Shop copy is unequipped while still MVP ────

    async def _make_current_mvp(self, who, role_id):
        now = datetime.now(timezone.utc)
        execute("INSERT INTO mvp_config (guild_id, mvp_role_id,"
                " announce_channel_id, cycle_hours, chat_word_weight,"
                " voice_minute_weight, enabled) VALUES (?,?,NULL,6,1.0,2.0,1)",
                (GUILD, int(role_id)))
        execute("INSERT INTO mvp_history (guild_id, user_id, user_display_name,"
                " cycle_start, cycle_end, score) VALUES (?,?,?,?,?,?)",
                (GUILD, who.id, "Current",
                 (now - timedelta(hours=5)).isoformat(), now.isoformat(), 90))
        execute("INSERT INTO mvp_cycle_state (guild_id,cycle_start,cycle_hours,last_settled_end)"
                " VALUES (?,?,6,?)", (GUILD, now.isoformat(), now.isoformat()))

    async def test_mvp_crown_keeps_the_role_when_the_shop_grant_is_unequipped(self):
        who, role = self._person(9623)
        guild, bot = self._guild(9623, (who, role))
        key = await self._shop_owns(9623)
        await self._make_current_mvp(who, 9623)
        result = await self._unequip_shop_role(guild, bot, 9623, key)
        self.assertTrue(result["success"], result)
        self.assertIn(role, who.roles,
                      "unequipping revoked a role the MVP award still grants")
        self.assertIsNone(self._slot(), "the equip slot was not cleared")

    async def test_mvp_role_is_removed_on_unequip_for_a_member_who_is_not_the_current_mvp(self):
        who, role = self._person(9624)
        guild, bot = self._guild(9624, (who, role))
        key = await self._shop_owns(9624)
        # Somebody else holds the current crown.
        await self._make_current_mvp(SimpleNamespace(id=424244), 9624)
        result = await self._unequip_shop_role(guild, bot, 9624, key)
        self.assertTrue(result["success"], result)
        self.assertNotIn(role, who.roles,
                         "a member who is not the MVP kept the role")
        self.assertIsNone(self._slot())

    # ── error semantics of the two new entitlement sources ───────────────

    async def test_absent_twitch_table_is_not_an_entitlement(self):
        """A database that predates the feature must not block removals."""
        execute("DROP TABLE twitch_config")
        self.assertIsNone(await TO.twitch_role_entitled(GUILD, USER, 9631))
        self.assertIsNone(await TO.mvp_role_entitled(GUILD, USER, 9631))

    async def test_unreadable_twitch_configuration_keeps_the_role(self):
        """Schema drift is "could not verify", which must never mean "remove"."""
        who, role = self._person(9632)
        guild, bot = self._guild(9632, (who, role))
        key = await self._shop_owns(9632)
        execute("ALTER TABLE twitch_config DROP COLUMN give_role_id")
        result = await self._unequip_shop_role(guild, bot, 9632, key)
        self.assertFalse(result["success"], result)
        self.assertIn("Could not verify role entitlements", result["error"])
        self.assertIn(role, who.roles,
                      "an unverifiable configuration stripped the role")
        self.assertEqual(self._slot()[1], key,
                         "the slot was cleared although nothing was verified")


class ReviewFindingsTests(unittest.IsolatedAsyncioTestCase):
    """Each test here failed against `87687c5`; see REVIEW_FINDINGS §D1-D5."""

    async def asyncSetUp(self):
        await reset_database()
        seed_member(balance=5000)
        purge_timed()
        for table in ("shop_purchase_operations", "inventory_items",
                      "equipped_roles", "leveling_active_boosts"):
            execute(f"DELETE FROM {table}")

    async def _settled(self, name, status=None):
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name=name, currency="balance",
            amount=100)
        await TO.update_purchase(op_id, status=status or TO.PURCHASE_REFUNDED,
                                 refunded=1)
        return op_id

    async def _store(self, op_id, spec):
        await TO.record_pending_delivery_rollback(op_id, spec, bot=None)

    def _raw(self, op_id):
        return rows("SELECT delivery_rollback FROM shop_purchase_operations"
                    " WHERE op_id=?", (op_id,))[0][0]

    # ── D1: the producer's own descriptor must not crash the check ──────

    async def test_d1_check_rollback_accepts_a_producer_descriptor_with_none_entry_key(self):
        """`entry_key: None` is what the Shop writes for every inventory product."""
        await set_quantity(GUILD, USER, "ReviewPotion", 1, source="shop")
        snap = rows(
            "SELECT id, quantity, item_type, source, metadata, created_at,"
            " updated_at FROM inventory_items WHERE item_name='ReviewPotion'")[0]
        op_id = await self._settled("ReviewPotion")
        spec = producer_spec(delivered_inventory=list(snap))
        await self._store(op_id, spec)
        self.assertIsNone(json.loads(self._raw(op_id))["entry_key"])

        verdict = await TO.rollback_retirement_evidence(op_id)
        self.assertFalse(verdict["safe"], str(verdict))
        # No purchase grant (set_quantity fixture): the legacy policy applies,
        # the snapshot row is diagnostic only.
        self.assertEqual(verdict["code"], "legacy_no_provenance", str(verdict))
        self.assertIn("no grant record", verdict["reason"])

        # And the real CLI, with no OWNER_ID, must complete normally.
        rc, out = self._cli("--op-id", op_id, "--check-rollback")
        self.assertEqual(rc, 1, out)
        self.assertNotIn("Traceback", out)
        self.assertNotIn("AttributeError", out)
        self.assertIn("Rollback retirement: NOT SAFE", out)

        # Once the delivered row is genuinely gone the same descriptor is SAFE.
        execute("DELETE FROM inventory_items WHERE id=?", (snap[0],))
        verdict = await TO.rollback_retirement_evidence(op_id)
        self.assertTrue(verdict["safe"], str(verdict))
        rc, out = self._cli("--op-id", op_id, "--check-rollback")
        self.assertEqual(rc, 0, out)
        self.assertIn("Rollback retirement: SAFE", out)

    async def test_d1_producer_descriptors_for_every_product_type_do_not_crash(self):
        """Every producer shape is consumable; a live effect is never "safe".

        The descriptors below are the ones `cogs/shop.py` writes, each paired
        with the effect that delivered product really leaves behind, so the
        verdict under test is "this cannot be retired", not merely "no crash".
        """
        exp = "2099-01-01T00:00:00+00:00"
        for label in ("potion", "title", "custom"):
            op_id = await self._settled(f"Type{label}")
            await set_quantity(GUILD, USER, f"Type{label}", 1, source="shop")
            snap = rows(
                "SELECT id, quantity, item_type, source, metadata, created_at,"
                " updated_at FROM inventory_items WHERE item_name=?",
                (f"Type{label}",))[0]
            await self._store(op_id, producer_spec(
                f"Type{label}", internal_type=label,
                delivered_inventory=list(snap)))
            verdict = await TO.rollback_retirement_evidence(op_id)
            self.assertFalse(verdict["safe"], f"{label}: {verdict}")
            rc, out = self._cli("--op-id", op_id, "--check-rollback")
            self.assertNotIn("Traceback", out, f"{label}: CLI crashed")

        # Timed product: its holding row is the effect.
        op_id = await self._settled("TypeTimerole")
        holding = execute(
            "INSERT INTO timed_holdings (guild_id, user_id, item_name,"
            " item_type, metadata, expires_at, role_id)"
            " VALUES (?,?,?,?,?,?,?)",
            (GUILD, USER, "TypeTimerole", "shop_custom",
             json.dumps({"origin_op_id": str(op_id)}), exp, 701))
        await self._store(op_id, producer_spec(
            "TypeTimerole", internal_type="temp_role", role_id=701,
            entry_key=f"h:{holding}"))
        self.assertFalse(
            (await TO.rollback_retirement_evidence(op_id))["safe"],
            "a live holding was reported as absent")
        rc, out = self._cli("--op-id", op_id, "--check-rollback")
        self.assertNotIn("Traceback", out)

        # XP boost: its row is the effect.
        op_id = await self._settled("TypeBoost")
        execute("INSERT INTO leveling_active_boosts"
                " (guild_id, user_id, multiplier, expires_at, source,"
                " origin_op_id) VALUES (?,?,2.0,?,'shop',?)",
                (GUILD, USER, exp, str(op_id)))
        await self._store(op_id, producer_spec(
            "TypeBoost", internal_type="xp_boost", boost_expires_at=exp))
        self.assertFalse(
            (await TO.rollback_retirement_evidence(op_id))["safe"],
            "a live boost was reported as absent")
        rc, out = self._cli("--op-id", op_id, "--check-rollback")
        self.assertNotIn("Traceback", out)

        # Permanent role: never machine-retirable (needs Discord state).
        op_id = await self._settled("TypeRole")
        await self._store(op_id, producer_spec(
            "TypeRole", internal_type="role", role_id=702))
        verdict = await TO.rollback_retirement_evidence(op_id)
        self.assertFalse(verdict["safe"], f"role: {verdict}")
        self.assertEqual(verdict["code"], "discord_state_unobservable")

    # ── D2: a non-executable descriptor is never retired or erased ──────

    async def test_d2_malformed_descriptors_are_never_retired_or_erased(self):
        cases = {
            "empty object": "{}",
            "null": "null",
            "list": "[1, 2]",
            "string": '"text"',
            "unparseable": "{not json",
            "empty object with flags": json.dumps(
                {"inventory_rolled_back": False, "equip_reconciled": False,
                 "role_reconciled": False}),
            "identity-less but typed": json.dumps(
                {"internal_type": "potion", "delivered_inventory": [999999]}),
        }
        for label, raw_value in cases.items():
            op_id = await self._settled(f"Malformed {label}")
            execute("UPDATE shop_purchase_operations SET delivery_rollback=?"
                    " WHERE op_id=?", (raw_value, op_id))
            verdict = await TO.rollback_retirement_evidence(op_id)
            self.assertFalse(verdict["safe"], f"{label}: reported safe")
            self.assertIn("code", verdict)
            ok, detail = await TO.retire_pending_rollback(
                op_id, confirmed=True, note="review regression")
            self.assertFalse(ok, f"{label}: retired ({detail})")
            self.assertEqual(
                self._raw(op_id), raw_value,
                f"{label}: the descriptor was rewritten; recovery evidence lost")

    async def test_d2_listing_reports_a_malformed_descriptor_as_malformed(self):
        """Operators must not be told a non-executable descriptor is "pending"."""
        op_id = await self._settled("MalformedShown")
        execute("UPDATE shop_purchase_operations SET delivery_rollback='{}'"
                " WHERE op_id=?", (op_id,))
        summaries = await TO._pending_rollback_summaries()
        self.assertIn(str(op_id), summaries)
        self.assertIn("not an executable descriptor", summaries[str(op_id)])
        self.assertNotIn("no reason recorded", summaries[str(op_id)])
        rc, out = self._cli()
        self.assertEqual(rc, 0, out)
        self.assertIn("preserved for diagnosis", out)

    async def test_d2_a_completed_descriptor_has_nothing_to_retire(self):
        op_id = await self._settled("AlreadyDone")
        execute("UPDATE shop_purchase_operations SET delivery_rollback=''"
                " WHERE op_id=?", (op_id,))
        verdict = await TO.rollback_retirement_evidence(op_id)
        self.assertFalse(verdict["safe"], str(verdict))
        ok, _ = await TO.retire_pending_rollback(
            op_id, confirmed=True, note="noop")
        self.assertFalse(ok)
        self.assertEqual(self._raw(op_id), "")

    # ── D3: evidence comes from the operation, never the descriptor ─────

    async def test_d3_foreign_guild_descriptor_cannot_hide_a_live_boost(self):
        exp = "2099-01-01T00:00:00+00:00"
        op_id = await self._settled("ForeignGuildBoost")
        execute("INSERT INTO leveling_active_boosts"
                " (guild_id, user_id, multiplier, expires_at, source,"
                " origin_op_id) VALUES (?,?,2.0,?,'shop',?)",
                (GUILD, USER, exp, str(op_id)))
        await self._store(op_id, producer_spec(
            "ForeignGuildBoost", internal_type="xp_boost",
            guild_id=GUILD + 1, boost_expires_at=exp))

        verdict = await TO.rollback_retirement_evidence(op_id)
        self.assertFalse(verdict["safe"], str(verdict))
        ok, detail = await TO.retire_pending_rollback(
            op_id, confirmed=True, note="review regression")
        self.assertFalse(ok, detail)
        self.assertEqual(
            rows("SELECT COUNT(*) FROM leveling_active_boosts"
                 " WHERE origin_op_id=?", (str(op_id),)), [(1,)],
            "the operation's own boost was lost while the descriptor hid it")

    async def test_d3_foreign_member_descriptor_cannot_hide_a_live_holding(self):
        exp = "2099-01-01T00:00:00+00:00"
        op_id = await self._settled("ForeignMemberHold")
        holding = execute(
            "INSERT INTO timed_holdings (guild_id, user_id, item_name, item_type,"
            " metadata, expires_at, role_id) VALUES (?,?,?,?,?,?,?)",
            (GUILD, USER, "ForeignMemberHold", "shop_custom",
             json.dumps({"origin_op_id": str(op_id)}), exp, 701))
        await self._store(op_id, producer_spec(
            "ForeignMemberHold", internal_type="temp_role", role_id=701,
            entry_key=f"h:{holding}", user_id=USER + 1))
        verdict = await TO.rollback_retirement_evidence(op_id)
        self.assertFalse(verdict["safe"], str(verdict))
        ok, _ = await TO.retire_pending_rollback(
            op_id, confirmed=True, note="review regression")
        self.assertFalse(ok)
        self.assertTrue(rows("SELECT id FROM timed_holdings WHERE id=?",
                             (holding,)))

    async def test_d3_live_holding_named_by_the_descriptor_blocks_retirement(self):
        exp = "2099-01-01T00:00:00+00:00"
        op_id = await self._settled("LiveHolding")
        holding = execute(
            "INSERT INTO timed_holdings (guild_id, user_id, item_name, item_type,"
            " metadata, expires_at, role_id) VALUES (?,?,?,?,?,?,?)",
            (GUILD, USER, "LiveHolding", "shop_custom",
             json.dumps({"origin_op_id": str(op_id)}), exp, 701))
        await self._store(op_id, producer_spec(
            "LiveHolding", internal_type="temp_role", role_id=701,
            entry_key=f"h:{holding}"))
        verdict = await TO.rollback_retirement_evidence(op_id)
        self.assertFalse(verdict["safe"], str(verdict))
        self.assertEqual(verdict["code"], "effects_live")

    async def test_d1_malformed_boost_ids_never_report_completion(self):
        """Only a real row id addresses a row; coercible values must not."""
        exp = "2099-01-01T00:00:00+00:00"
        for bad in ("1", " 1", "\x001", 0, -5, 1.7, True, [1], {"id": 1}, "١"):
            op_id = await self._settled(f"BadBoost{abs(hash(str(bad))) % 10000}")
            execute("INSERT INTO leveling_active_boosts"
                    " (guild_id, user_id, multiplier, expires_at, source,"
                    " origin_op_id) VALUES (?,?,2.0,?,'shop',?)",
                    (GUILD, USER, exp, str(op_id)))
            spec = producer_spec(
                json.loads(self._raw(op_id))["item_name"]
                if self._raw(op_id) else "BadBoost",
                internal_type="xp_boost", boost_id=bad,
                boost_expires_at=exp)
            await self._store(op_id, spec)
            res = await TO.compensate_late_delivery(op_id, dict(spec))
            self.assertFalse(res["complete"], f"{bad!r} reported completion")
            self.assertEqual(
                rows("SELECT COUNT(*) FROM leveling_active_boosts"
                     " WHERE origin_op_id=?", (str(op_id),)), [(1,)],
                f"{bad!r} deleted the live boost")
            verdict = await TO.rollback_retirement_evidence(op_id)
            self.assertFalse(verdict["safe"], f"{bad!r} looked retirable")

    async def test_d3_missing_provenance_is_not_evidence_of_absence(self):
        """A legacy row with no `origin_op_id` could be this purchase's grant."""
        exp = "2099-01-01T00:00:00+00:00"
        boost_op = await self._settled("LegacyBoost")
        execute("INSERT INTO leveling_active_boosts"
                " (guild_id, user_id, multiplier, expires_at, source,"
                " origin_op_id) VALUES (?,?,2.0,?,'shop',NULL)",
                (GUILD, USER, exp))
        await self._store(boost_op, producer_spec(
            "LegacyBoost", internal_type="xp_boost", boost_id=1,
            boost_expires_at=exp))
        verdict = await TO.rollback_retirement_evidence(boost_op)
        self.assertFalse(verdict["safe"], str(verdict))
        self.assertEqual(verdict["code"], "provenance_unprovable")
        ok, _ = await TO.retire_pending_rollback(
            boost_op, confirmed=True, note="review regression")
        self.assertFalse(ok)
        self.assertEqual(
            rows("SELECT COUNT(*) FROM leveling_active_boosts"), [(1,)])

        hold_op = await self._settled("LegacyHold")
        holding = execute(
            "INSERT INTO timed_holdings (guild_id, user_id, item_name, item_type,"
            " metadata, expires_at, role_id) VALUES (?,?,?,?,NULL,?,?)",
            (GUILD, USER, "LegacyHold", "shop_custom", exp, 702))
        await self._store(hold_op, producer_spec(
            "LegacyHold", internal_type="temp_role", role_id=702,
            entry_key=f"h:{holding}"))
        execute("DELETE FROM timed_holdings WHERE id=?", (holding,))
        orphan = execute(
            "INSERT INTO timed_holdings (guild_id, user_id, item_name, item_type,"
            " metadata, expires_at, role_id) VALUES (?,?,?,?,NULL,?,?)",
            (GUILD, USER, "LegacyHold", "shop_custom", exp, 702))
        # Re-point the descriptor at a holding that does not exist, leaving the
        # unattributable row as the only candidate.
        spec = json.loads(self._raw(hold_op))
        spec["entry_key"] = "h:999999"
        execute("UPDATE shop_purchase_operations SET delivery_rollback=?"
                " WHERE op_id=?", (json.dumps(spec), hold_op))
        verdict = await TO.rollback_retirement_evidence(hold_op)
        self.assertFalse(verdict["safe"], str(verdict))
        self.assertEqual(verdict["code"], "provenance_unprovable",
                         f"unattributable holding {orphan} was treated as absent")

    async def test_d3_control_a_fully_absent_operation_is_retirable(self):
        op_id = await self._settled("ReallyGone")
        await self._store(op_id, producer_spec(
            "ReallyGone", delivered_inventory=[999999, 1, "potion", "shop",
                                               None, None, None]))
        verdict = await TO.rollback_retirement_evidence(op_id)
        self.assertTrue(verdict["safe"], str(verdict))
        self.assertEqual(verdict["code"], "proven_absent")
        ok, detail = await TO.retire_pending_rollback(
            op_id, confirmed=True, note="verified absent")
        self.assertTrue(ok, detail)
        self.assertEqual(self._raw(op_id), "")
        self.assertIn("Rollback retired by operator",
                      (await TO.get_purchase(op_id))["detail"] or "")

    # ── CP1: `unequip_role` must not erase a slot equipped while it waits ──

    async def test_unequip_role_does_not_erase_a_slot_equipped_while_discord_is_awaited(self):
        """The await on Discord is the failure window, not just the DB read.

        `unequip_role` validates the slot, awaits entitlement checks and
        `member.remove_roles`, and then deletes the member's equipment row. A
        legitimate equip that lands inside that await owns the slot by the time
        the delete runs, and only an identity predicate in the DELETE keeps it.
        """
        from utils.equip_engine import record_equipped, unequip_role

        old_role = role_stub(9611, "RaceOldRole")
        new_role = role_stub(9612, "RaceNewRole")
        roles = {9611: old_role, 9612: new_role}
        _, person, bot, guild = purchase_ctx(granted_role=old_role)
        guild.get_role = lambda rid: roles.get(int(rid))
        person.roles = [old_role]
        old_id = await TO.grant_timed_holding(
            GUILD, USER, "RaceOldRole", expires_at=iso_in(2),
            item_type="temp_role", metadata={"role_id": 9611}, role_id=9611)
        old_key = f"h:{old_id}"
        await record_equipped(GUILD, USER, "RaceOldRole", role_id=9611,
                             entry_key=old_key, role_added=True)
        self.assertEqual(
            rows("SELECT item_name, entry_key FROM equipped_roles"),
            [("RaceOldRole", old_key)])

        async def _racing_remove(role, reason=None):
            # A concurrent, entirely legitimate equip lands while this call is
            # suspended on the Discord round-trip.
            await record_equipped(GUILD, USER, "RaceNewRole", role_id=9612,
                                  entry_key="h:new")
            person.roles = [r for r in person.roles if r.id != role.id]

        person.remove_roles = AsyncMock(side_effect=_racing_remove)

        result = await unequip_role(bot, GUILD, USER, "RaceOldRole",
                                    entry_key=old_key)

        self.assertEqual(
            rows("SELECT item_name, entry_key, role_id FROM equipped_roles"),
            [("RaceNewRole", "h:new", 9612)],
            "the slot equipped during the await was erased by the stale unequip")
        self.assertIsNot(result.get("item_name"), "RaceNewRole",
                         "the stale unequip reported the new slot as removed")
        self.assertFalse(
            result.get("success"),
            f"a stale unequip claimed the equip state changed: {result}")
        self.assertIn("changed", str(result.get("error", "")).lower())

    async def test_unequip_role_legacy_null_key_predicate_uses_the_role_id(self):
        """A legacy slot's identity is (NULL entry_key, role_id).

        A concurrent equip that lands in the await installs a legacy record for
        a DIFFERENT role, so the predicate must not match on `NULL` alone.
        """
        from utils.equip_engine import record_equipped, unequip_role

        old_role = role_stub(9613, "LegacyRaceOld")
        new_role = role_stub(9614, "LegacyRaceNew")
        roles = {9613: old_role, 9614: new_role}
        _, person, bot, guild = purchase_ctx(granted_role=old_role)
        guild.get_role = lambda rid: roles.get(int(rid))
        person.roles = [old_role]
        await record_equipped(GUILD, USER, "LegacyRaceOld", role_id=9613,
                              entry_key=None, role_added=True)

        async def _racing_remove(role, reason=None):
            await record_equipped(GUILD, USER, "LegacyRaceNew", role_id=9614,
                                  entry_key=None)
            person.roles = [r for r in person.roles if r.id != role.id]

        person.remove_roles = AsyncMock(side_effect=_racing_remove)
        result = await unequip_role(bot, GUILD, USER, "LegacyRaceOld")

        self.assertEqual(
            rows("SELECT item_name, entry_key, role_id FROM equipped_roles"),
            [("LegacyRaceNew", None, 9614)],
            "the legacy predicate matched the wrong role's slot")
        self.assertFalse(result.get("success"), str(result))

    # ── D4: a pending rollback must never become unreachable ────────────

    async def test_d4_delivered_resolution_is_refused_while_compensation_pends(self):
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name="PendingOrphan",
            currency="balance", amount=100)
        await TO.update_purchase(op_id, status=TO.PURCHASE_FAILED, charged=1,
                                 stock_reserved=1)
        await self._store(op_id, producer_spec(
            "PendingOrphan", delivered_inventory=[999999, 1, "potion", "shop",
                                                  None, None, None]))

        res = await TO.resolve_purchase_operation(
            op_id, action="delivered", confirmed=True, note="review regression")
        self.assertFalse(res["success"], str(res))
        self.assertIn("delivery_rollback", res["error"])
        self.assertEqual(
            rows("SELECT status FROM shop_purchase_operations WHERE op_id=?",
                 (op_id,)), [("failed",)],
            "the operation was transitioned to delivered anyway")
        self.assertTrue(self._raw(op_id), "the descriptor was dropped")

        # Still reachable by the runtime's retry scan.
        stats = await TO.reconcile_delivery_rollbacks(bot=None, limit=50)
        self.assertTrue(stats["completed"] or stats["errors"], str(stats))

        rc, out = self._cli("--op-id", op_id, "--resolve", "delivered",
                            "--yes", "--note", "review regression")
        self.assertEqual(rc, 1, out)
        self.assertIn("cannot", out.lower())

    async def test_d4_delivered_resolution_still_works_without_a_rollback(self):
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name="CleanUncertain",
            currency="balance", amount=100)
        await TO.update_purchase(op_id, status=TO.PURCHASE_UNCERTAIN)
        res = await TO.resolve_purchase_operation(
            op_id, action="delivered", confirmed=True, note="verified in Discord")
        self.assertTrue(res["success"], str(res))
        self.assertEqual(res["status"], TO.PURCHASE_DELIVERED)

    async def test_d4_a_completed_rollback_also_blocks_delivered(self):
        op_id = await TO.open_purchase(
            GUILD, USER, item_id=1, item_name="CompensatedAlready",
            currency="balance", amount=100)
        await TO.update_purchase(op_id, status=TO.PURCHASE_FAILED)
        execute("UPDATE shop_purchase_operations SET delivery_rollback=''"
                " WHERE op_id=?", (op_id,))
        res = await TO.resolve_purchase_operation(
            op_id, action="delivered", confirmed=True, note="too late")
        self.assertFalse(res["success"], str(res))
        self.assertIn("already completed", res["error"])

    # ── D5: the cleanup must not erase a slot that changed underneath ───

    async def test_d5_clear_equip_leaves_a_slot_equipped_after_it_was_read(self):
        from utils import equip_engine
        from utils.equip_engine import record_equipped

        await record_equipped(GUILD, USER, "OldColor", role_id=701,
                              entry_key="h:old")
        real_get = equip_engine.get_equipped
        fired = {"n": 0}

        async def racing_get(guild_id, user_id):
            slot = await real_get(guild_id, user_id)
            if fired["n"] == 0:
                fired["n"] += 1
                await record_equipped(GUILD, USER, "NewColor", role_id=702,
                                      entry_key="h:new")
            return slot

        equip_engine.get_equipped = racing_get
        try:
            cleared = await TO.clear_equip_for_holding(GUILD, USER, "h:old",
                                                       role_id=701)
        finally:
            equip_engine.get_equipped = real_get

        self.assertFalse(cleared, "a stale cleanup reported clearing a slot")
        self.assertEqual(
            rows("SELECT item_name, entry_key, role_id FROM equipped_roles"),
            [("NewColor", "h:new", 702)],
            "the cleanup erased equipment installed after it read the slot")

    async def test_d5_legacy_slot_cleanup_is_conditional_too(self):
        from utils import equip_engine
        from utils.equip_engine import record_equipped

        await record_equipped(GUILD, USER, "Legacy", role_id=701,
                              entry_key=None)
        real_get = equip_engine.get_equipped
        fired = {"n": 0}

        async def racing_get(guild_id, user_id):
            slot = await real_get(guild_id, user_id)
            if fired["n"] == 0:
                fired["n"] += 1
                await record_equipped(GUILD, USER, "Fresh", role_id=702,
                                      entry_key="h:fresh")
            return slot

        equip_engine.get_equipped = racing_get
        try:
            cleared = await TO.clear_equip_for_holding(GUILD, USER, "h:none",
                                                       role_id=701)
        finally:
            equip_engine.get_equipped = real_get
        self.assertFalse(cleared)
        self.assertEqual(
            rows("SELECT entry_key FROM equipped_roles"), [("h:fresh",)],
            "the role_id fallback deleted a slot written by another equipper")

    async def test_d5_legitimate_cleanup_still_clears_its_own_slot(self):
        from utils.equip_engine import record_equipped

        await record_equipped(GUILD, USER, "Mine", role_id=701,
                              entry_key="h:mine")
        self.assertTrue(
            await TO.clear_equip_for_holding(GUILD, USER, "h:mine",
                                             role_id=701))
        self.assertEqual(rows("SELECT COUNT(*) FROM equipped_roles"), [(0,)])

    async def test_d5_expiry_cleanup_does_not_erase_a_newer_equip(self):
        """The `expire_one` caller gets the same guarantee end to end."""
        from utils import equip_engine
        from utils.equip_engine import record_equipped

        past = (TO.utcnow() - timedelta(hours=2)).isoformat()
        holding = execute(
            "INSERT INTO timed_holdings (guild_id, user_id, item_name, item_type,"
            " metadata, expires_at, role_id) VALUES (?,?,?,?,?,?,NULL)",
            (GUILD, USER, "OldTimed", "shop_custom", None, past))
        await record_equipped(GUILD, USER, "OldTimed", role_id=700,
                              entry_key=f"h:{holding}")
        real_get = equip_engine.get_equipped
        fired = {"n": 0}

        async def racing_get(guild_id, user_id):
            slot = await real_get(guild_id, user_id)
            if fired["n"] == 0:
                fired["n"] += 1
                await record_equipped(GUILD, USER, "BrandNew", role_id=999,
                                      entry_key="h:brandnew")
            return slot

        equip_engine.get_equipped = racing_get
        try:
            from utils.timed_ownership import expire_one
            result = await expire_one(None, {
                "id": holding, "entry_key": f"h:{holding}",
                "guild_id": GUILD, "user_id": USER, "item_name": "OldTimed",
                "item_type": "shop_custom", "metadata": None,
                "expires_at": past, "role_id": None, "source": "shop",
            })
        finally:
            equip_engine.get_equipped = real_get
        self.assertEqual(result["status"], "removed", str(result))
        self.assertEqual(
            rows("SELECT entry_key FROM equipped_roles"), [("h:brandnew",)],
            "expiry cleanup erased a newer equip slot")

    # ── the shared root cause, retested at the new boundary ─────────────

    async def test_d5_expired_role_item_cleanup_is_conditional(self):
        """`cleanup_expired_role_item` had the same read-then-delete shape."""
        from utils import equip_engine
        from utils.equip_engine import record_equipped
        from utils.inventory import set_quantity

        await set_quantity(GUILD, USER, "ExpiredTempRole", 1,
                           item_type="temp_role", source="shop",
                           metadata={"role_id": 750})
        # The slot must key to the row this cleanup will match, otherwise the
        # function returns before touching anything and the test proves nothing.
        row_id = rows("SELECT id FROM inventory_items WHERE guild_id=? AND"
                      " user_id=? AND item_name='ExpiredTempRole'",
                      (GUILD, USER))[0][0]
        await record_equipped(GUILD, USER, "ExpiredTempRole", role_id=750,
                              entry_key=f"i:{row_id}")
        real_get = equip_engine.get_equipped
        fired = {"n": 0}

        async def racing_get(guild_id, user_id):
            slot = await real_get(guild_id, user_id)
            if fired["n"] == 0:
                fired["n"] += 1
                # A legitimate purchase equips a different entry between the
                # check and the delete.
                await record_equipped(guild_id, user_id, "NewlyBought",
                                      role_id=750, entry_key="i:99")
            return slot

        equip_engine.get_equipped = racing_get
        try:
            await equip_engine.cleanup_expired_role_item(GUILD, USER, 750)
        finally:
            equip_engine.get_equipped = real_get
        self.assertEqual(
            rows("SELECT item_name, entry_key FROM equipped_roles"),
            [("NewlyBought", "i:99")],
            "expired-item cleanup erased an equip written after its check")

    async def test_d5_equip_cleanup_is_idempotent(self):
        from utils.equip_engine import record_equipped

        await record_equipped(GUILD, USER, "Mine", role_id=701,
                              entry_key="h:mine")
        self.assertTrue(await TO.clear_equip_for_holding(
            GUILD, USER, "h:mine", role_id=701))
        self.assertFalse(await TO.clear_equip_for_holding(
            GUILD, USER, "h:mine", role_id=701),
            "a second clear reported clearing a slot that was already gone")

    async def test_all_regression_classes_are_discoverable(self):
        """Both documented invocation modes must reach every regression class."""
        import inspect
        import sys as _sys
        module = _sys.modules[__name__]
        expected = {
            "RollbackOwnershipBoundaryTests": ("test_a_", "test_b_", "test_c_",
                                               "test_d_", "test_e_", "test_f_"),
            "OperatorCliTests": ("test_cli_",),
            "ReviewFindingsTests": ("test_d1_", "test_d2_", "test_d3_",
                                    "test_d4_", "test_d5_"),
        }
        for class_name, prefixes in expected.items():
            cls = getattr(module, class_name, None)
            self.assertIsNotNone(cls, f"{class_name} is not defined")
            methods = [n for n in dir(cls) if n.startswith("test_")]
            for prefix in prefixes:
                self.assertTrue(
                    any(m.startswith(prefix) for m in methods),
                    f"{class_name} has no {prefix}* test")
            self.assertTrue(inspect.iscoroutinefunction(
                getattr(cls, methods[0])), "expected async tests")

    async def test_entry_point_is_last(self):
        """Script mode must reach every class (D6/test-invocation correction)."""
        import pathlib
        text = pathlib.Path(__file__).read_text(encoding="utf-8")
        idx = text.index('if __name__ == "__main__":')
        tail = text[idx:]
        self.assertEqual(
            [ln for ln in tail.splitlines() if ln.startswith("class ")],
            [],
            "a test class is defined after the __main__ entry point, so "
            "script mode would skip it")
        for name in ("RollbackOwnershipBoundaryTests", "OperatorCliTests",
                     "ReviewFindingsTests"):
            self.assertLess(text.index(f"class {name}"), idx,
                            f"{name} is defined after the entry point")
        for name in ("test_d1_", "test_d2_", "test_d3_", "test_d4_", "test_d5_"):
            self.assertLess(text.index(f"async def {name}"), idx)

    def _cli(self, *args):
        import os
        import subprocess
        import sys
        from phase1_support import DB_FILE
        env = {k: v for k, v in os.environ.items() if k != "OWNER_ID"}
        proc = subprocess.run(
            [sys.executable, "scripts/recover_shop_purchases.py",
             "--db", str(DB_FILE), *args],
            cwd=str(Path(__file__).resolve().parent),
            env=env, capture_output=True, text=True, timeout=180)
        return proc.returncode, proc.stdout + proc.stderr


# Everything below the entry point used to be unreachable in script mode
# (`python test_timed_ownership.py`), which silently skipped the ownership-
# boundary and operator-CLI regressions. The entry point is now the last
# statement in the file, and `test_entry_point_is_last` keeps it there.
if __name__ == "__main__":
    unittest.main(verbosity=2)
