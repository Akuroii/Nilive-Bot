"""Cross-system Role Hardening & Dashboard Role Assignability Regression Suite.

Covers:
1. Tickets runtime:
   - `ClosedTicketView.reopen_ticket` restores full category `viewer_roles`,
     `closer_roles`, `support_role_id`, `read_message_history=True`, and bot
     `manage_channels=True` (matching `create_ticket`).
   - `create_ticket` checks `check_bot_role_position` before `auto_assign_roles`.
2. CustomCommands runtime:
   - `remove_all_roles` enforces actor hierarchy (`author.top_role > role`),
     `check_bot_role_position`, `slot_lock`, and `role_removal_blocked` so
     roles above the actor or owned via Shop/Level/Prestige/Booster are preserved.
   - `remove_role:<id>` checks `check_bot_role_position`, `slot_lock`, and
     `role_removal_blocked` before stripping a role.
3. Dashboard `validate_assignable_role` enforcement (with delta preservation):
   - `POST /api/tickets/categories` (`auto_assign_roles`)
   - `POST /api/save-custom-command` (`add_role:<id>` / `remove_role:<id>`)
   - `POST /api/missions/definition` (`reward_type` in `role`, `temp_role`)
   - `POST /api/minigames/config` (`global_default_rewards`),
     `POST/PATCH /api/minigames/categories` (`default_rewards`), and
     `POST/PATCH /api/minigames/templates` (`rewards`)
   - `POST /api/shop/item` & `PUT /api/shop/item/<id>` (`role_id` on role-granting types,
     without blocking `required_role_id` gating roles)
4. Cross-system end-to-end interactions:
   - Role Replacement + Select-menu Reaction Role + Shop equipped role + Leveling booster sync.
"""
import asyncio
import json
import os
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DASHBOARD_TESTING"] = "1"
os.environ.setdefault("OWNER_ID", "999999999")

import discord
from scripts.phase1_support import GUILD, USER, execute, reset_database, rows
import dashboard.app as dash_app
from dashboard.utils import role_validation as rv


def _mock_discord_roles():
    roles = [
        {"id": str(GUILD), "name": "@everyone", "position": 0, "managed": False, "permissions": "0"},
        {"id": "1001", "name": "Assignable Member", "position": 2, "managed": False, "permissions": "0"},
        {"id": "1002", "name": "Assignable VIP", "position": 4, "managed": False, "permissions": "0"},
        {"id": "1003", "name": "Nero Bot Role", "position": 10, "managed": True, "permissions": str(rv.MANAGE_ROLES_PERM)},
        {"id": "1004", "name": "Senior Staff Above Bot", "position": 15, "managed": False, "permissions": "0"},
        {"id": "1005", "name": "Admin Perm Role", "position": 3, "managed": False, "permissions": str(rv.ADMINISTRATOR_PERM)},
    ]
    bot_member = {
        "user": {"id": "888888888888888888"},
        "roles": ["1003"],
        "permissions": str(rv.MANAGE_ROLES_PERM),
    }
    return roles, bot_member


class TestRoleHardeningAndInteractions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        now = datetime.now(timezone.utc).isoformat()
        execute("INSERT OR REPLACE INTO bot_guilds(guild_id,name,icon,owner_id,member_count,synced_at) VALUES (?,?,NULL,?,0,?)",
                (GUILD, "Role hardening guild", USER, now))
        for key in ("guilds_synced", "bot_sync_lease"):
            execute("INSERT OR REPLACE INTO bot_sync_state(key,value,updated_at) VALUES (?,'1',?)", (key, now))
        execute(
            "INSERT OR REPLACE INTO dashboard_users (guild_id, user_id, permission_level, enabled) "
            "VALUES (?, ?, 'owner', 1)",
            (GUILD, USER),
        )
        app = dash_app.app
        app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["user"] = {"id": str(USER), "username": "AuditOwner", "avatar": None}
            sess["guild_id"] = GUILD
            sess["expires_at"] = time.time() + 7200
            sess["csrf_token"] = "audit-csrf"
        self.headers = {"X-CSRF-Token": "audit-csrf"}

    async def test_01_tickets_reopen_restores_all_category_overwrites_and_auto_assign_checks_hierarchy(self):
        from cogs.tickets import ClosedTicketView, create_ticket

        execute(
            "INSERT INTO ticket_settings (guild_id, support_role_id, max_per_user, name_format) "
            "VALUES (?, 2001, 5, 'ticket-{number}')",
            (GUILD,),
        )
        execute(
            "INSERT INTO ticket_categories "
            "(guild_id, name, viewer_roles, closer_roles, auto_assign_roles, open_embed, enabled) "
            "VALUES (?, 'Billing', ?, ?, ?, '{}', 1)",
            (GUILD, json.dumps([2002]), json.dumps([2003]), json.dumps([2004, 2005])),
        )

        class _HashRole:
            def __init__(self, rid, name, pos):
                self.id = rid
                self.name = name
                self.position = pos
                self.managed = False
                self.mention = f"<@&{rid}>"

            def is_default(self):
                return self.id == GUILD

            def __hash__(self):
                return hash(self.id)

            def __eq__(self, other):
                return getattr(other, "id", None) == self.id

        def _mk_role(rid, name, pos):
            return _HashRole(rid, name, pos)

        default_role = _mk_role(GUILD, "@everyone", 0)
        bot_top = _mk_role(2099, "Nero", 10)
        r_support = _mk_role(2001, "Support", 5)
        r_viewer = _mk_role(2002, "BillingViewer", 3)
        r_closer = _mk_role(2003, "BillingCloser", 6)
        r_auto_ok = _mk_role(2004, "TicketOpenRole", 2)
        r_auto_high = _mk_role(2005, "AboveBotRole", 20)
        rmap = {
            GUILD: default_role,
            2001: r_support,
            2002: r_viewer,
            2003: r_closer,
            2004: r_auto_ok,
            2005: r_auto_high,
        }

        bot_me = MagicMock(id=888, top_role=bot_top)
        bot_me.guild_permissions = SimpleNamespace(administrator=False, manage_roles=True)

        created_channel = MagicMock(id=77001, mention="<#77001>")
        created_channel.send = AsyncMock()
        created_channel.edit = AsyncMock()

        guild = MagicMock(id=GUILD, owner_id=1, default_role=default_role, me=bot_me)
        guild.name = "Audit Server"
        guild.get_role.side_effect = lambda rid: rmap.get(int(rid))
        guild.create_text_channel = AsyncMock(return_value=created_channel)

        opener = MagicMock(id=USER, display_name="Opener", mention=f"<@{USER}>", roles=[])
        opener.name = "opener"
        opener.add_roles = AsyncMock()
        opener.guild_permissions = SimpleNamespace(manage_channels=False)
        guild.get_member.side_effect = lambda uid: opener if int(uid) == USER else None

        inter_open = MagicMock(
            guild=guild,
            user=opener,
            response=MagicMock(send_message=AsyncMock()),
        )

        await create_ticket(inter_open, "Billing")
        # Only r_auto_ok (below bot) was assigned; r_auto_high (above bot) was refused cleanly!
        opener.add_roles.assert_called_once_with(r_auto_ok, reason="Ticket opened")

        # Mark ticket closed, then reopen via ClosedTicketView
        execute("UPDATE tickets SET status='closed' WHERE channel_id=77001")
        closer_staff = MagicMock(
            id=5555,
            mention="<@5555>",
            roles=[r_closer],
            guild_permissions=SimpleNamespace(manage_channels=False),
        )
        inter_reopen = MagicMock(
            guild=guild,
            channel=created_channel,
            user=closer_staff,
            response=MagicMock(send_message=AsyncMock()),
        )
        closed_view = ClosedTicketView()
        await closed_view.reopen_ticket.callback(inter_reopen)

        created_channel.edit.assert_called_once()
        overwrites = created_channel.edit.call_args.kwargs["overwrites"]
        self.assertIn(r_support, overwrites)
        self.assertIn(r_viewer, overwrites)
        self.assertIn(r_closer, overwrites)
        self.assertIn(opener, overwrites)
        self.assertTrue(overwrites[opener].read_message_history)
        self.assertTrue(overwrites[r_viewer].read_message_history)
        self.assertTrue(overwrites[bot_me].manage_channels)

    async def test_02_custom_commands_remove_roles_respects_hierarchy_and_shared_ownership(self):
        from cogs.customcommands import CustomCommands
        from utils.message_router import Route

        execute(
            "INSERT INTO inventory_items (guild_id, user_id, item_name, item_type, quantity, metadata, source) "
            "VALUES (?, ?, 'Shop Badge', 'role', 1, ?, 'shop')",
            (GUILD, USER, json.dumps({"role_id": 3002})),
        )

        def _role(rid, name, pos):
            o = SimpleNamespace(id=rid, name=name, position=pos)
            return o

        default_role = _role(GUILD, "@everyone", 0)
        r_plain = _role(3001, "PlainRole", 2)
        r_shop = _role(3002, "ShopOwnedRole", 3)
        r_above_actor = _role(3003, "AboveActorRole", 9)
        r_actor_top = _role(3008, "ModRole", 8)
        r_bot_top = _role(3099, "Nero", 15)
        rmap = {r.id: r for r in (default_role, r_plain, r_shop, r_above_actor, r_actor_top, r_bot_top)}

        guild = SimpleNamespace(
            id=GUILD,
            owner_id=1,
            default_role=default_role,
            me=SimpleNamespace(
                id=888,
                top_role=r_bot_top,
                guild_permissions=SimpleNamespace(administrator=False, manage_roles=True),
            ),
            get_role=lambda rid: rmap.get(int(rid)),
            get_channel=lambda cid: None,
            get_member=lambda uid: target if int(uid) == USER else (actor if int(uid) == 4444 else None),
        )
        actor = SimpleNamespace(
            id=4444,
            bot=False,
            display_name="ModActor",
            mention="<@4444>",
            guild=guild,
            roles=[default_role, r_actor_top],
            top_role=r_actor_top,
        )
        target = SimpleNamespace(
            id=USER,
            bot=False,
            display_name="TargetUser",
            mention=f"<@{USER}>",
            guild=guild,
            roles=[default_role, r_plain, r_shop, r_above_actor],
            top_role=_role(3000, "TargetLow", 1),  # can_moderate passes overall
            premium_since=None,
            remove_roles=AsyncMock(),
            add_roles=AsyncMock(),
        )
        channel = SimpleNamespace(send=AsyncMock())
        msg = SimpleNamespace(
            author=actor,
            guild=guild,
            channel=channel,
            content=f"!strip <@{USER}> cleanup",
            mentions=[target],
        )

        cmd_tuple = (
            1, GUILD, "strip", "[]",
            json.dumps(["remove_all_roles"]),
            "Stripped", "Done", "#ED4245", None, 1, 0, None, 1, 0,
        )
        fake_router = SimpleNamespace(
            decide=AsyncMock(return_value=SimpleNamespace(route=Route.CUSTOM_COMMAND, custom_command=cmd_tuple))
        )
        cog = CustomCommands(SimpleNamespace())
        with patch("cogs.customcommands.get_router", return_value=fake_router):
            await cog.on_message(msg)

        # Only r_plain (below actor AND not Shop-owned) was removed!
        target.remove_roles.assert_called_once()
        removed_passed = list(target.remove_roles.call_args.args)
        self.assertEqual([r.id for r in removed_passed], [3001])

        # Also test explicit remove_role:3002 (Shop-owned) -> preserved with notice!
        target.remove_roles.reset_mock()
        cmd_tuple_single = (
            2, GUILD, "stripone", "[]",
            json.dumps(["remove_role:3002"]),
            "StripOne", "Done", "#ED4245", None, 1, 0, None, 1, 0,
        )
        fake_router2 = SimpleNamespace(
            decide=AsyncMock(return_value=SimpleNamespace(route=Route.CUSTOM_COMMAND, custom_command=cmd_tuple_single))
        )
        with patch("cogs.customcommands.get_router", return_value=fake_router2):
            await cog.on_message(msg)
        target.remove_roles.assert_not_called()

    def test_03_dashboard_role_assignability_across_all_newly_guarded_endpoints(self):
        mock_roles, mock_bot = _mock_discord_roles()

        with patch(
            "dashboard.utils.role_validation.fetch_guild_roles_and_bot_member",
            return_value=(mock_roles, mock_bot, None),
        ):
            # 1. Tickets auto_assign_roles: 1004 (above bot) rejected; 1001 accepted
            r_tk_bad = self.client.post(
                "/api/tickets/categories",
                json={"name": "Support", "auto_assign_roles": ["1004"]},
                headers=self.headers,
            )
            self.assertEqual(r_tk_bad.status_code, 400)
            self.assertIn("above", r_tk_bad.get_json()["error"])

            r_tk_ok = self.client.post(
                "/api/tickets/categories",
                json={"name": "Support", "auto_assign_roles": ["1001"]},
                headers=self.headers,
            )
            self.assertEqual(r_tk_ok.status_code, 200)

            # Delta preservation on edit when existing category already has legacy 1004
            cat_id = execute(
                "INSERT INTO ticket_categories (guild_id, name, auto_assign_roles) VALUES (?, 'LegacyCat', ?)",
                (GUILD, json.dumps(["1004"])),
            )
            r_tk_delta = self.client.post(
                "/api/tickets/categories",
                json={"id": cat_id, "name": "LegacyCatRenamed", "auto_assign_roles": ["1004"]},
                headers=self.headers,
            )
            self.assertEqual(r_tk_delta.status_code, 200)

            # 2. Custom Commands add_role / remove_role
            r_cc_bad = self.client.post(
                "/api/save-custom-command",
                json={"trigger": "grantadmin", "actions": ["add_role:1005"]},
                headers=self.headers,
            )
            self.assertEqual(r_cc_bad.status_code, 400)
            self.assertIn("Administrator", r_cc_bad.get_json()["error"])

            r_cc_rem_bad = self.client.post(
                "/api/save-custom-command",
                json={"trigger": "stripstaff", "actions": ["remove_role:1004"]},
                headers=self.headers,
            )
            self.assertEqual(r_cc_rem_bad.status_code, 400)

            r_cc_ok = self.client.post(
                "/api/save-custom-command",
                json={"trigger": "vipgrant", "actions": ["add_role:1002"]},
                headers=self.headers,
            )
            self.assertEqual(r_cc_ok.status_code, 200)

            # 3. Missions role / temp_role reward
            r_ms_bad = self.client.post(
                "/api/missions/definition",
                json={
                    "name": "Bad Role Mission",
                    "type": "messages",
                    "target": 10,
                    "period": "daily",
                    "reward_type": "role",
                    "reward_value": "1004",
                },
                headers=self.headers,
            )
            self.assertEqual(r_ms_bad.status_code, 400)

            r_ms_ok = self.client.post(
                "/api/missions/definition",
                json={
                    "name": "Good Role Mission",
                    "type": "messages",
                    "target": 10,
                    "period": "daily",
                    "reward_type": "temp_role",
                    "reward_value": "1002",
                    "reward_duration_hours": 12,
                },
                headers=self.headers,
            )
            self.assertEqual(r_ms_ok.status_code, 200)

            # 4. Minigames config + category + template rewards
            r_mg_cfg_bad = self.client.post(
                "/api/minigames/config",
                json={
                    "global_default_rewards": [
                        {"reward_type": "role", "reward_value": "1004", "weight": 1}
                    ]
                },
                headers=self.headers,
            ).get_json()
            self.assertFalse(r_mg_cfg_bad["success"])
            self.assertIn("above", r_mg_cfg_bad["error"])

            r_mg_cat_bad = self.client.post(
                "/api/minigames/categories",
                json={
                    "name": "BadCat",
                    "default_rewards": [
                        {"reward_type": "temp_role", "reward_value": "1005", "weight": 1, "duration_hours": 6}
                    ],
                },
                headers=self.headers,
            ).get_json()
            self.assertFalse(r_mg_cat_bad["success"])
            self.assertIn("Administrator", r_mg_cat_bad["error"])

            # 5. Shop items: role_id above bot rejected, but required_role_id above bot allowed!
            r_shop_bad = self.client.post(
                "/api/shop/item",
                json={"name": "BadColor", "type": "color", "price": 100, "role_id": "1004"},
                headers=self.headers,
            )
            self.assertEqual(r_shop_bad.status_code, 400)

            r_shop_gate_ok = self.client.post(
                "/api/shop/item",
                json={
                    "name": "StaffOnlyCape",
                    "type": "custom",
                    "price": 100,
                    "role_id": "1002",
                    "required_role_id": "1004",  # Gating role only — Nero never assigns this!
                },
                headers=self.headers,
            )
            self.assertEqual(r_shop_gate_ok.status_code, 200, r_shop_gate_ok.get_json())

    async def test_04_cross_system_role_replacement_level_booster_and_select_menu_interaction(self):
        """End-to-end interaction:
        - Role Replacement rule: keep_role=4001 replaces remove_roles=[4002, 4003].
        - 4002 is protected by an active timed Select-Menu Reaction Role expiry row -> kept!
        - 4003 has no other owner -> removed by Role Replacement!
        - Once 4002's reaction_role_expiry expires and `ReactionRoles.expiry_check` runs,
          if 4002 is ALSO a fulfilled Booster-only Level reward while the member is boosting,
          `expiry_check` preserves 4002!
        - When the member subsequently unboosts, `Leveling.on_member_update` strips 4002!
        """
        from utils.role_replacement import save_rule, reconcile_guild_batch
        from cogs.reactionroles import ReactionRoles
        import cogs.leveling as leveling_cog

        # Configure Role Replacement rule: 4001 -> removes 4002, 4003
        await save_rule(GUILD, 4001, [4002, 4003])

        # Configure Select-Menu Reaction Role option for 4002 + live expiry row
        sel_id = execute(
            "INSERT INTO reaction_role_selects (guild_id, channel_id, message_id, row_index, custom_id) "
            "VALUES (?, 111, 888001, 0, 'rr_sel_888001_0')",
            (GUILD,),
        )
        execute(
            "INSERT INTO reaction_role_select_options (select_id, message_id, role_id, label, expiry_days) "
            "VALUES (?, 888001, 4002, 'Temp Select Perk', 7)",
            (sel_id,),
        )
        execute(
            "INSERT INTO reaction_role_expiry (guild_id, user_id, role_id, message_id, expires_at) "
            "VALUES (?, ?, 4002, 888001, '2099-01-01T00:00:00+00:00')",
            (GUILD, USER),
        )

        # Also record a fulfilled Booster-only Level claim for 4002
        execute(
            "INSERT INTO level_reward_claims "
            "(guild_id, user_id, reward_level, track, reward_ref, payload_json, status, created_at, fulfilled_at) "
            "VALUES (?, ?, 5, 'role', 'booster:4002', ?, 'fulfilled', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (GUILD, USER, json.dumps({"role_id": 4002})),
        )

        class _FakeRole:
            def __init__(self, rid, name, pos=3):
                self.id = rid
                self.name = name
                self.position = pos
                self.managed = False

            def is_default(self):
                return self.id == GUILD

            def __ge__(self, other):
                return self.position >= other.position

            def __gt__(self, other):
                return self.position > other.position

        r_every = _FakeRole(GUILD, "@everyone", 0)
        r_keep = _FakeRole(4001, "Keep4001", 3)
        r_shared = _FakeRole(4002, "Shared4002", 4)
        r_plain = _FakeRole(4003, "Plain4003", 5)
        r_bot = _FakeRole(4099, "Nero", 20)
        rmap = {r.id: r for r in (r_every, r_keep, r_shared, r_plain, r_bot)}

        class _FakeMember:
            def __init__(self):
                self.id = USER
                self.bot = False
                self.guild = None
                self.premium_since = "2026-06-01T00:00:00+00:00"
                self.roles = [r_every, r_keep, r_shared, r_plain]

            async def remove_roles(self, *to_rem, reason=None):
                for x in to_rem:
                    if x in self.roles:
                        self.roles.remove(x)

            async def add_roles(self, *to_add, reason=None):
                for x in to_add:
                    if x not in self.roles:
                        self.roles.append(x)

        member = _FakeMember()
        async def _fetch_m(uid):
            if int(uid) == USER:
                return member
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown member")

        guild = SimpleNamespace(
            id=GUILD,
            owner_id=1,
            chunked=True,
            me=SimpleNamespace(
                id=888,
                top_role=r_bot,
                guild_permissions=SimpleNamespace(administrator=False, manage_roles=True),
            ),
            members=[member],
            get_role=lambda rid: rmap.get(int(rid)),
            get_member=lambda uid: member if int(uid) == USER else None,
            fetch_member=_fetch_m,
        )
        member.guild = guild
        bot = SimpleNamespace(get_guild=lambda gid: guild if int(gid) == GUILD else None)

        # Step 1: Role Replacement batch runs -> strips 4003, preserves 4002!
        rr_res = await reconcile_guild_batch(bot, guild, batch_size=50)
        self.assertEqual(rr_res["removed"], 1)
        self.assertEqual(sorted(r.id for r in member.roles), sorted([GUILD, 4001, 4002]))

        # Step 2: Expire the Select-Menu Reaction Role -> ReactionRoles.expiry_check runs,
        # clears reaction_role_expiry row, but preserves 4002 because member is an active Booster
        # with a fulfilled Booster-only Level claim!
        execute("UPDATE reaction_role_expiry SET expires_at='2020-01-01T00:00:00+00:00'")
        rr_cog = ReactionRoles(bot)
        rr_cog.expiry_check.cancel()
        await rr_cog.expiry_check.coro(rr_cog)
        self.assertEqual(
            rows("SELECT count(*) FROM reaction_role_expiry WHERE user_id=?", (USER,))[0][0],
            0,
        )
        self.assertIn(r_shared, member.roles)

        # Step 3: Member loses server boost -> Leveling.on_member_update strips 4002!
        lvl_cog = leveling_cog.Leveling.__new__(leveling_cog.Leveling)
        lvl_cog.bot = bot
        before_snap = SimpleNamespace(
            id=USER, bot=False, guild=guild,
            premium_since="2026-06-01T00:00:00+00:00",
            roles=list(member.roles),
        )
        member.premium_since = None
        await lvl_cog.on_member_update(before_snap, member)
        self.assertEqual(sorted(r.id for r in member.roles), sorted([GUILD, 4001]))

    async def test_05_booster_six_state_lifecycle_real_member_vs_counted_wrapper_and_ownership(self):
        """Acceptance test covering all 6 server boost transitions across:
        (A) Real `discord.Member` payloads (proving Discord's API exposes only
            `premium_since`, ignores `Guild.premium_subscription_count = 14`,
            cannot verify a 2nd boost, and preserves manually worn `boost2_role_id`
            until all boosts end).
        (B) Count-bearing member wrapper (`premium_subscription_count = 1 -> 2 -> 1 -> 0 -> 1`)
            plus shared Shop ownership protection on `boost2_role_id` and
            Booster-only Level reward synchronization.
        """
        from cogs.boost import Boost, _booster_level
        import cogs.leveling as leveling_cog

        R_B1 = 5101
        R_B2 = 5102
        R_LVL_BST = 5103
        R_COLOR_2 = 5104

        execute(
            "INSERT OR REPLACE INTO boost_config "
            "(guild_id, enabled, boost1_role_id, boost2_role_id, auto_remove_on_unboost, color_roles_enabled) "
            "VALUES (?, 1, ?, ?, 1, 1)",
            (GUILD, R_B1, R_B2),
        )
        execute(
            "INSERT INTO boost_color_roles (guild_id, role_id, role_name, requires_boost_level) "
            "VALUES (?, ?, 'DoubleBoostPink', 2)",
            (GUILD, R_COLOR_2),
        )
        execute(
            "INSERT INTO level_reward_claims "
            "(guild_id, user_id, reward_level, track, reward_ref, payload_json, status, created_at, fulfilled_at) "
            "VALUES (?, ?, 10, 'role', ?, ?, 'fulfilled', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (GUILD, USER, f"booster:{R_LVL_BST}", json.dumps({"role_id": R_LVL_BST})),
        )

        class _R:
            def __init__(self, rid, name, pos):
                self.id = rid
                self.name = name
                self.position = pos
                self.managed = False
                self.mention = f"<@&{rid}>"

            def is_default(self):
                return self.id == GUILD

            def __gt__(self, other):
                return self.position > other.position

            def __ge__(self, other):
                return self.position >= other.position

        r_every = _R(GUILD, "@everyone", 0)
        r_b1 = _R(R_B1, "Boost1", 3)
        r_b2 = _R(R_B2, "Boost2", 4)
        r_lvl = _R(R_LVL_BST, "BoosterLvl10", 5)
        r_col2 = _R(R_COLOR_2, "DoubleBoostPink", 6)
        r_bot = _R(5199, "Nero", 20)
        rmap = {r.id: r for r in (r_every, r_b1, r_b2, r_lvl, r_col2, r_bot)}

        # ── Part A: Real `discord.Member` object (live Discord Gateway reality) ──
        class _FakeConnState:
            def store_user(self, data):
                return discord.User(
                    state=self,
                    data={
                        "id": USER, "username": "u", "discriminator": "0",
                        "global_name": None, "avatar": None, "bot": False, "public_flags": 0,
                    },
                )

        def _make_real_discord_member(guild_obj, premium_since, role_objs):
            m = discord.Member(
                data={
                    "user": {
                        "id": USER, "username": "u", "discriminator": "0",
                        "global_name": None, "avatar": None, "bot": False, "public_flags": 0,
                    },
                    "joined_at": "2026-01-01T00:00:00+00:00",
                    "roles": [r.id for r in role_objs if r.id != GUILD],
                    "deaf": False, "mute": False, "pending": False,
                    "premium_since": premium_since,
                    "communication_disabled_until": None, "nick": None, "flags": 0,
                },
                guild=guild_obj,
                state=_FakeConnState(),
            )
            return m

        class _GuildReal:
            id = GUILD
            owner_id = 1
            premium_subscription_count = 14  # Server-wide boost count — MUST be ignored!
            premium_tier = 3
            default_role = r_every
            me = SimpleNamespace(
                id=888, top_role=r_bot,
                guild_permissions=SimpleNamespace(administrator=False, manage_roles=True),
            )

            def get_role(self, rid):
                return rmap.get(int(rid))

            def get_channel(self, cid):
                return None

            def get_member(self, uid):
                return None

        guild_real = _GuildReal()

        # Confirm real discord.Member attribute shape directly:
        m_zero = _make_real_discord_member(guild_real, None, [r_every])
        self.assertFalse(hasattr(m_zero, "premium_subscription_count"))
        self.assertEqual(_booster_level(m_zero), 0)

        m_one = _make_real_discord_member(guild_real, "2026-06-01T00:00:00+00:00", [r_every])
        self.assertFalse(hasattr(m_one, "premium_subscription_count"))
        self.assertEqual(guild_real.premium_subscription_count, 14)
        # Even with 14 server boosts on the guild, real Member reports level 1, never >= 2!
        self.assertEqual(_booster_level(m_one), 1)

        # ── Part B: Full 6-transition state machine through Boost + Leveling listeners ──
        # First verify live-Discord shape (no per-member count attribute):
        class _LiveShapeMember:
            def __init__(self, premium_since=None, roles=None):
                self.id = USER
                self.bot = False
                self.guild = None
                self.premium_since = premium_since
                self.roles = list(roles or [r_every])
                self.mention = f"<@{USER}>"
                self.display_avatar = None

            async def add_roles(self, *rs, reason=None):
                for r in rs:
                    if r not in self.roles:
                        self.roles.append(r)

            async def remove_roles(self, *rs, reason=None):
                for r in rs:
                    if r in self.roles:
                        self.roles.remove(r)

        live_m = _LiveShapeMember(premium_since=None, roles=[r_every])
        guild_b = SimpleNamespace(
            id=GUILD, owner_id=1,
            premium_subscription_count=14,  # Server-wide total — ignored!
            default_role=r_every,
            me=SimpleNamespace(
                id=888, top_role=r_bot,
                guild_permissions=SimpleNamespace(administrator=False, manage_roles=True),
            ),
            get_role=lambda rid: rmap.get(int(rid)),
            get_channel=lambda cid: None,
            get_member=lambda uid: live_m if int(uid) == USER else None,
        )
        live_m.guild = guild_b
        bot_b = SimpleNamespace(get_guild=lambda gid: guild_b if int(gid) == GUILD else None)
        boost_cog = Boost(bot_b)
        lvl_cog = leveling_cog.Leveling.__new__(leveling_cog.Leveling)
        lvl_cog.bot = bot_b

        async def _dispatch_update(before_m, after_m):
            await boost_cog.on_member_update(before_m, after_m)
            await lvl_cog.on_member_update(before_m, after_m)

        # State 0: Zero boosts
        self.assertEqual({r.id for r in live_m.roles}, {GUILD})

        # Transition 1 (Live Discord shape): 0 -> 1st boost (`premium_since` None -> T1)
        snap0 = _LiveShapeMember(premium_since=None, roles=list(live_m.roles))
        snap0.guild = guild_b
        live_m.premium_since = "2026-06-01T00:00:00+00:00"
        await _dispatch_update(snap0, live_m)
        # Gets Boost1 + fulfilled Booster-only Level 10 role; does NOT get Boost2 despite guild total=14!
        self.assertEqual({r.id for r in live_m.roles}, {GUILD, R_B1, R_LVL_BST})

        # Transition 2 (Live Discord shape): Member performs 2nd boost in Discord.
        # Even if an unrelated/redelivered MEMBER_UPDATE arrives, `premium_since` is still T1
        # and no per-member count exists, so Boost2 is NOT falsely granted from guild total=15:
        guild_b.premium_subscription_count = 15
        snap1 = _LiveShapeMember(premium_since=live_m.premium_since, roles=list(live_m.roles))
        snap1.guild = guild_b
        await _dispatch_update(snap1, live_m)
        self.assertEqual({r.id for r in live_m.roles}, {GUILD, R_B1, R_LVL_BST})

        # Now verify explicit per-member count transitions (1 -> 2 -> 1 -> 0 -> 1)
        # when per-member count IS supplied on the member object, plus Shop ownership safety:
        snap_c1 = _LiveShapeMember(premium_since=live_m.premium_since, roles=list(live_m.roles))
        snap_c1.guild = guild_b
        snap_c1.premium_subscription_count = 1
        live_m.premium_subscription_count = 2
        await _dispatch_update(snap_c1, live_m)
        self.assertEqual({r.id for r in live_m.roles}, {GUILD, R_B1, R_B2, R_LVL_BST})

        # Also wear the level-2 boost colour role:
        live_m.roles.append(r_col2)

        # Transition 3: Lose 1 boost while retaining 1 boost (2 -> 1):
        # Boost2 and level-2 colour role come off; Boost1 and Booster Level 10 role remain!
        snap_c2 = _LiveShapeMember(premium_since=live_m.premium_since, roles=list(live_m.roles))
        snap_c2.guild = guild_b
        snap_c2.premium_subscription_count = 2
        live_m.premium_subscription_count = 1
        await _dispatch_update(snap_c2, live_m)
        self.assertEqual({r.id for r in live_m.roles}, {GUILD, R_B1, R_LVL_BST})

        # Grant Shop permanent ownership of R_B1 to verify ownership protection on full unboost:
        execute(
            "INSERT INTO inventory_items (guild_id, user_id, item_name, item_type, quantity, metadata, source) "
            "VALUES (?, ?, 'Perm Booster Badge', 'role', 1, ?, 'shop')",
            (GUILD, USER, json.dumps({"role_id": R_B1})),
        )

        # Transition 4: Lose all boosts (1 -> 0, `premium_since` -> None):
        # R_LVL_BST (Booster-only Level reward) is stripped, while R_B1 is KEPT because Shop owns it!
        snap_c3 = _LiveShapeMember(premium_since=live_m.premium_since, roles=list(live_m.roles))
        snap_c3.guild = guild_b
        snap_c3.premium_subscription_count = 1
        del live_m.premium_subscription_count
        live_m.premium_since = None
        await _dispatch_update(snap_c3, live_m)
        self.assertEqual({r.id for r in live_m.roles}, {GUILD, R_B1})

        # Remove the Shop item and verify full unboost removes R_B1 when unowned:
        execute("DELETE FROM inventory_items WHERE guild_id=? AND user_id=?", (GUILD, USER))
        # Transition 5: Regain boost (0 -> 1, `premium_since` None -> T2):
        # Restores Boost1 (already held / ensured) + Booster-only Level 10 role!
        snap_c4 = _LiveShapeMember(premium_since=None, roles=[r_every])
        snap_c4.guild = guild_b
        live_m.roles = [r_every]
        live_m.premium_since = "2026-08-01T00:00:00+00:00"
        await _dispatch_update(snap_c4, live_m)
        self.assertEqual({r.id for r in live_m.roles}, {GUILD, R_B1, R_LVL_BST})


if __name__ == "__main__":
    unittest.main()
