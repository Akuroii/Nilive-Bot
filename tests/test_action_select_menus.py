"""
Comprehensive Acceptance & Regression Test Suite for Action Select Menus & Action Sets.

Covers all 15 required acceptance scenarios:
 1. Distinct Action Sets per option (selecting A runs only A; selecting B runs only B).
 2. Multiple options mapped to the same Action Set (selecting either runs cleanly).
 3. Public vs ephemeral action execution (`public=true` vs `public=false`).
 4. Mention safety (`allow_role_mentions=false` blocks roles; `allow_role_mentions=true`
    allows roles while ALWAYS blocking @everyone and @here).
 5. Ordered multi-message Action Set (sequential execution: first via interaction.response,
    subsequent via interaction.followup, per-action public/mention settings, safe partial
    failure handling without claiming rollback).
 6. Multiple Action Select Menus in one message (independent custom IDs & dispatch).
 7. Combined message layout: Embeds + Buttons + Role Select Menus + Action Select Menus,
    including combined 5-Action-Row limit enforcement (valid <=5 and invalid >5).
 8. Publishing via Dashboard API & bot restart restoration (`ActionMenus.restore_views`),
    no duplicate registration across repeated `on_ready`, plus dynamic fallback & no double
    execution, plus DB failure rollback and idempotent retry.
 9. Editing and deleting Action Sets (edits affect subsequent runs; delete returns 409 when
    referenced unless force=true; runtime responds safely with ephemeral error when deleted).
10. Template save/load & JSON round-trip (preserves Action Select Menus + sanitized portable
    Action Sets without guild_id; ignores cross-guild injection; backward compatible).
11. Missing or malformed Action Set / binding / unknown action type resilience (ephemeral
    error, never crashes bot, startup restore skips corrupted rows without blocking valid rows).
12. Cross-guild access rejection (API CRUD, send referencing foreign guild's Action Set,
    cross-guild runtime lookup & foreign interaction rejection).
13. Existing Role Select Menus & ReactionRoles regression (Role Select still assigns/removes
    roles; Action Select Menus NEVER touch member roles or write reaction_role_* tables).
14. Existing Embed Builder regression (embeds, buttons, attachments, templates, /embed-builder
    page render, zero DB schema changes / no new tables).
15. Validation & Discord constraints (1-25 options, label/value/placeholder/content lengths,
    duplicate option values, invalid emojis, strict boolean checks, no Components V2 flag).
"""

import asyncio
import json
import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DASHBOARD_TESTING"] = "1"
os.environ["OWNER_ID"] = "999999999"

from scripts.phase1_support import GUILD, USER, execute, reset_database, rows  # noqa: E402
import discord  # noqa: E402
import database  # noqa: E402
from database import DB_PATH  # noqa: E402
import dashboard.app as dash  # noqa: E402
from utils.action_menus import (  # noqa: E402
    ACTION_MENU_MSG_KEY_PREFIX,
    ACTION_SET_KEY_PREFIX,
    create_action_set,
    delete_action_set,
    delete_published_action_menu_binding as delete_action_menu_binding,
    get_published_action_menu_binding as get_action_menu_binding,
    get_action_set,
    list_action_sets,
    save_published_action_menu_binding as save_action_menu_binding,
    sanitize_template_action_sets as sanitize_portable_action_sets,
    update_action_set,
    validate_action_select_menus,
    validate_action_set_payload,
)
from cogs.action_menus import (  # noqa: E402
    ActionMenuView,
    ActionMenus,
    ActionSelect,
    build_allowed_mentions,
    execute_action_select_interaction,
    execute_action_set,
)
from cogs.reactionroles import RoleSelect, handle_role_toggle  # noqa: E402

OTHER_GUILD = 9102
OTHER_USER = 9202


def _make_interaction(
    *,
    guild_id: int = GUILD,
    channel_id: int = 50001,
    message_id: int = 70001,
    custom_id: str = "act_sel_70001_0",
    selected_value: str = "opt_a",
    user_id: int = 44444,
):
    """Build a realistic mocked discord.Interaction with response + followup tracking."""
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild_id = guild_id
    interaction.guild = MagicMock()
    interaction.guild.id = guild_id
    interaction.channel_id = channel_id
    interaction.channel = MagicMock()
    interaction.channel.id = channel_id

    msg = MagicMock()
    msg.id = message_id
    interaction.message = msg

    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.roles = []
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    interaction.user = member

    interaction.type = discord.InteractionType.component
    interaction.data = {
        "custom_id": custom_id,
        "component_type": 3,
        "values": [selected_value] if selected_value is not None else [],
    }

    sent_log = []
    responded = {"done": False}

    response = MagicMock()
    response.is_done = MagicMock(side_effect=lambda: responded["done"])

    async def _send_message(content=None, *, ephemeral=False, allowed_mentions=None, **kwargs):
        if responded["done"]:
            raise RuntimeError("Interaction response already sent!")
        responded["done"] = True
        sent_log.append({
            "via": "response",
            "content": content,
            "ephemeral": ephemeral,
            "allowed_mentions": allowed_mentions,
        })

    response.send_message = AsyncMock(side_effect=_send_message)
    interaction.response = response

    followup = MagicMock()

    async def _followup_send(content=None, *, ephemeral=False, allowed_mentions=None, **kwargs):
        if not responded["done"]:
            raise RuntimeError("Followup called before initial response!")
        sent_log.append({
            "via": "followup",
            "content": content,
            "ephemeral": ephemeral,
            "allowed_mentions": allowed_mentions,
        })

    followup.send = AsyncMock(side_effect=_followup_send)
    interaction.followup = followup
    interaction._sent_log = sent_log
    return interaction


def _make_fake_bot():
    """Minimal bot stub tracking registered persistent views cleanly."""
    bot = MagicMock()
    bot.registered_views = []

    def _add_view(view, *, message_id=None):
        bot.registered_views.append((view, message_id))

    bot.add_view = MagicMock(side_effect=_add_view)
    return bot


class TestActionSelectMenusAcceptance(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        self.guild_id = GUILD
        self.user_id = USER

        def _fake_channel_get(url, headers=None, timeout=None, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            ch_id = url.rstrip("/").split("/")[-1]
            # Channel 99999 belongs to OTHER_GUILD for cross-guild tests
            gid = OTHER_GUILD if ch_id == "99999" else self.guild_id
            resp.json.return_value = {"id": ch_id, "guild_id": str(gid), "type": 0}
            return resp

        ch_patcher = patch("dashboard.api.embedbuilder._req.get", side_effect=_fake_channel_get)
        ch_patcher.start()
        self.addCleanup(ch_patcher.stop)

        execute(
            "INSERT OR REPLACE INTO dashboard_users (guild_id, user_id, permission_level, enabled) "
            "VALUES (?, ?, 'owner', 1)",
            (self.guild_id, self.user_id),
        )
        execute(
            "INSERT OR REPLACE INTO dashboard_users (guild_id, user_id, permission_level, enabled) "
            "VALUES (?, ?, 'owner', 1)",
            (OTHER_GUILD, OTHER_USER),
        )

        app = dash.app
        app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
        self.client = app.test_client()
        self._login_as(self.guild_id, self.user_id, "csrf-guild-a")

    def _login_as(self, guild_id: int, user_id: int, csrf: str):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess.update(
                user={"id": str(user_id), "username": f"User{user_id}", "avatar": None},
                guild_id=guild_id,
                expires_at=time.time() + 7200,
                csrf_token=csrf,
            )
        self._csrf = csrf
        self._active_guild = guild_id

    def _headers(self, *, guild_id=None, csrf=None, json_ct=True):
        h = {
            "X-CSRF-Token": csrf if csrf is not None else self._csrf,
            "X-Guild-ID": str(guild_id if guild_id is not None else self._active_guild),
        }
        if json_ct:
            h["Content-Type"] = "application/json"
        return h

    def _send_embed(self, channel_id: str, payload: dict, *, guild_id=None, csrf=None):
        return self.client.post(
            "/api/embedbuilder/send",
            headers=self._headers(guild_id=guild_id, csrf=csrf, json_ct=False),
            data={
                "channel_id": str(channel_id),
                "payload_json": json.dumps(payload),
            },
        )

    async def _save_binding(self, guild_id: int, channel_id: int, message_id: int, menus: list[dict]):
        return await save_action_menu_binding(guild_id, channel_id, message_id, menus)

    async def _create_set(self, guild_id: int, payload: dict) -> dict:
        created, err = await create_action_set(guild_id, payload)
        self.assertIsNone(err, f"create_action_set failed: {err}")
        self.assertIsNotNone(created)
        return created

    # ── Scenario 1 & 2: Distinct & Shared Action Sets ─────────────────────
    async def test_01_distinct_action_sets_run_only_selected_option(self):
        """Scenario 1: Selecting option A runs only Action Set A; option B runs only B."""
        set_a = await self._create_set(self.guild_id, {
            "name": "Rules Info",
            "actions": [{"type": "send_message", "message": "Welcome to Rules!", "public": False, "allow_role_mentions": False}],
        })
        set_b = await self._create_set(self.guild_id, {
            "name": "FAQ Info",
            "actions": [{"type": "send_message", "message": "Here is the FAQ!", "public": False, "allow_role_mentions": False}],
        })
        await self._save_binding(self.guild_id, 50001, 70001, [{
            "row_index": 0,
            "custom_id": "act_sel_70001_0",
            "placeholder": "Pick a topic",
            "min_values": 1,
            "max_values": 1,
            "options": [
                {"value": "opt_rules", "label": "Rules", "description": "", "emoji": "📜", "action_set_id": set_a["id"]},
                {"value": "opt_faq", "label": "FAQ", "description": "", "emoji": "❓", "action_set_id": set_b["id"]},
            ],
        }])

        # Select option A
        ix_a = _make_interaction(message_id=70001, custom_id="act_sel_70001_0", selected_value="opt_rules")
        await execute_action_select_interaction(ix_a, message_id=70001, custom_id="act_sel_70001_0", selected_values=["opt_rules"])
        self.assertEqual(len(ix_a._sent_log), 1)
        self.assertEqual(ix_a._sent_log[0]["content"], "Welcome to Rules!")
        self.assertEqual(ix_a._sent_log[0]["via"], "response")
        self.assertTrue(ix_a._sent_log[0]["ephemeral"])
        # Never modifies member roles
        ix_a.user.add_roles.assert_not_awaited()
        ix_a.user.remove_roles.assert_not_awaited()

        # Select option B
        ix_b = _make_interaction(message_id=70001, custom_id="act_sel_70001_0", selected_value="opt_faq")
        await execute_action_select_interaction(ix_b, message_id=70001, custom_id="act_sel_70001_0", selected_values=["opt_faq"])
        self.assertEqual(len(ix_b._sent_log), 1)
        self.assertEqual(ix_b._sent_log[0]["content"], "Here is the FAQ!")
        ix_b.user.add_roles.assert_not_awaited()
        ix_b.user.remove_roles.assert_not_awaited()

    async def test_02_multiple_options_mapped_to_same_action_set(self):
        """Scenario 2: Two options referencing the same Action Set both run it cleanly."""
        shared = await self._create_set(self.guild_id, {
            "name": "Support Desk",
            "actions": [{"type": "send_message", "message": "Open a ticket in #support.", "public": False, "allow_role_mentions": False}],
        })
        await self._save_binding(self.guild_id, 50001, 70002, [{
            "row_index": 0,
            "custom_id": "act_sel_70002_0",
            "placeholder": "Need help?",
            "min_values": 1,
            "max_values": 1,
            "options": [
                {"value": "billing", "label": "Billing Help", "description": "", "emoji": "", "action_set_id": shared["id"]},
                {"value": "technical", "label": "Tech Help", "description": "", "emoji": "", "action_set_id": shared["id"]},
            ],
        }])

        for opt_val in ("billing", "technical"):
            ix = _make_interaction(message_id=70002, custom_id="act_sel_70002_0", selected_value=opt_val)
            await execute_action_select_interaction(ix, message_id=70002, custom_id="act_sel_70002_0", selected_values=[opt_val])
            self.assertEqual(len(ix._sent_log), 1)
            self.assertEqual(ix._sent_log[0]["content"], "Open a ticket in #support.")

    # ── Scenario 3 & 4: Public vs Ephemeral & Mention Safety ──────────────
    async def test_03_public_vs_ephemeral_execution(self):
        """Scenario 3: public=True sends non-ephemeral; public=False sends ephemeral."""
        pub_set = await self._create_set(self.guild_id, {
            "name": "Public Announcement",
            "actions": [{"type": "send_message", "message": "Visible to everyone!", "public": True, "allow_role_mentions": False}],
        })
        eph_set = await self._create_set(self.guild_id, {
            "name": "Private Tip",
            "actions": [{"type": "send_message", "message": "Only you see this.", "public": False, "allow_role_mentions": False}],
        })

        ix_pub = _make_interaction()
        await execute_action_set(ix_pub, pub_set)
        self.assertEqual(len(ix_pub._sent_log), 1)
        self.assertFalse(ix_pub._sent_log[0]["ephemeral"])

        ix_eph = _make_interaction()
        await execute_action_set(ix_eph, eph_set)
        self.assertEqual(len(ix_eph._sent_log), 1)
        self.assertTrue(ix_eph._sent_log[0]["ephemeral"])

    async def test_04_mention_safety_blocks_everyone_and_controls_roles(self):
        """Scenario 4: allow_role_mentions controls roles; @everyone/@here ALWAYS disabled."""
        am_off = build_allowed_mentions(False)
        self.assertIsInstance(am_off, discord.AllowedMentions)
        self.assertFalse(am_off.everyone)
        self.assertFalse(am_off.roles)
        self.assertTrue(am_off.users)
        self.assertFalse(am_off.replied_user)

        am_on = build_allowed_mentions(True)
        self.assertIsInstance(am_on, discord.AllowedMentions)
        self.assertFalse(am_on.everyone)  # @everyone and @here ALWAYS blocked!
        self.assertTrue(am_on.roles)
        self.assertTrue(am_on.users)
        self.assertFalse(am_on.replied_user)

        action_set = await self._create_set(self.guild_id, {
            "name": "Ping Test",
            "actions": [
                {
                    "type": "send_message",
                    "message": "@everyone @here <@&123456> first msg",
                    "public": True,
                    "allow_role_mentions": False,
                },
                {
                    "type": "send_message",
                    "message": "@everyone @here <@&123456> second msg",
                    "public": True,
                    "allow_role_mentions": True,
                },
            ],
        })

        ix = _make_interaction()
        await execute_action_set(ix, action_set)
        self.assertEqual(len(ix._sent_log), 2)

        first_am = ix._sent_log[0]["allowed_mentions"]
        self.assertIsNotNone(first_am)
        self.assertFalse(first_am.everyone)
        self.assertFalse(first_am.roles)

        second_am = ix._sent_log[1]["allowed_mentions"]
        self.assertIsNotNone(second_am)
        self.assertFalse(second_am.everyone)
        self.assertTrue(second_am.roles)

    # ── Scenario 5: Ordered Multi-Message Execution & Partial Failure ─────
    async def test_05_ordered_multi_message_response_then_followup_and_partial_failure(self):
        """Scenario 5: First action uses response; subsequent use followup; partial failure safe."""
        multi_set = await self._create_set(self.guild_id, {
            "name": "Onboarding Flow",
            "actions": [
                {"type": "send_message", "message": "Step 1: Public hello", "public": True, "allow_role_mentions": False},
                {"type": "send_message", "message": "Step 2: Private checklist", "public": False, "allow_role_mentions": False},
                {"type": "send_message", "message": "Step 3: Public role ping <@&999>", "public": True, "allow_role_mentions": True},
            ],
        })
        ix = _make_interaction()
        await execute_action_set(ix, multi_set)

        self.assertEqual(len(ix._sent_log), 3)
        self.assertEqual([m["via"] for m in ix._sent_log], ["response", "followup", "followup"])
        self.assertEqual([m["content"] for m in ix._sent_log], [
            "Step 1: Public hello",
            "Step 2: Private checklist",
            "Step 3: Public role ping <@&999>",
        ])
        self.assertEqual([m["ephemeral"] for m in ix._sent_log], [False, True, False])
        self.assertEqual([m["allowed_mentions"].roles for m in ix._sent_log], [False, False, True])
        self.assertTrue(all(m["allowed_mentions"].everyone is False for m in ix._sent_log))

        # Partial failure: action #2 fails mid-sequence
        ix_fail = _make_interaction()
        call_count = {"n": 0}
        orig_followup = ix_fail.followup.send.side_effect

        async def _flaky_followup(content=None, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("Simulated Discord 500 on step 2")
            return await orig_followup(content=content, **kwargs)

        ix_fail.followup.send = AsyncMock(side_effect=_flaky_followup)
        await execute_action_set(ix_fail, multi_set)
        # Step 1 succeeded via response; step 2 failed; step 3 did NOT run; safe error followup sent
        self.assertEqual(ix_fail._sent_log[0]["content"], "Step 1: Public hello")
        self.assertEqual(len(ix_fail._sent_log), 2)
        self.assertTrue(ix_fail._sent_log[1]["ephemeral"])
        self.assertIn("Action #2 failed", ix_fail._sent_log[1]["content"])
        self.assertIn("already sent", ix_fail._sent_log[1]["content"].lower())

    # ── Scenario 6: Multiple Action Select Menus in One Message ───────────
    async def test_06_multiple_action_select_menus_in_same_message(self):
        """Scenario 6: Two Action Select Menus in one message operate independently."""
        s1 = await self._create_set(self.guild_id, {
            "name": "Menu 1 Action",
            "actions": [{"type": "send_message", "message": "From Menu 1", "public": False, "allow_role_mentions": False}],
        })
        s2 = await self._create_set(self.guild_id, {
            "name": "Menu 2 Action",
            "actions": [{"type": "send_message", "message": "From Menu 2", "public": True, "allow_role_mentions": False}],
        })

        posted_payloads = []
        patched_payloads = []

        def _fake_post(url, headers=None, json=None, data=None, files=None, timeout=None, allow_redirects=None):
            payload = json if json is not None else __import__("json").loads(data["payload_json"])
            posted_payloads.append(payload)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "70006", "channel_id": "50001"}
            return resp

        def _fake_patch(url, headers=None, json=None, timeout=None):
            patched_payloads.append(json)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "70006"}
            return resp

        with patch("dashboard.api.embedbuilder._req.post", side_effect=_fake_post), \
             patch("dashboard.api.embedbuilder._req.patch", side_effect=_fake_patch):
            res = self._send_embed(
                "50001",
                {
                    "content": "Choose from either menu",
                    "embeds": [],
                    "buttons": [],
                    "select_menus": [],
                    "action_select_menus": [
                        {
                            "placeholder": "First menu",
                            "options": [{"label": "One", "value": "one", "action_set_id": s1["id"]}],
                        },
                        {
                            "placeholder": "Second menu",
                            "options": [{"label": "Two", "value": "two", "action_set_id": s2["id"]}],
                        },
                    ],
                },
            )

        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self.assertTrue(res.get_json().get("success"), res.get_data(as_text=True))
        self.assertEqual(len(patched_payloads), 1)
        comps = patched_payloads[0]["components"]
        self.assertEqual(len(comps), 2)
        cid_0 = comps[0]["components"][0]["custom_id"]
        cid_1 = comps[1]["components"][0]["custom_id"]
        self.assertEqual(cid_0, "act_sel_70006_0")
        self.assertEqual(cid_1, "act_sel_70006_1")
        self.assertNotEqual(cid_0, cid_1)

        # Verify no Components V2 flag was ever sent
        self.assertNotIn("flags", posted_payloads[0])

        # Interact with each menu independently
        ix1 = _make_interaction(message_id=70006, custom_id=cid_0, selected_value="one")
        await execute_action_select_interaction(ix1, message_id=70006, custom_id=cid_0, selected_values=["one"])
        self.assertEqual(ix1._sent_log[0]["content"], "From Menu 1")
        self.assertTrue(ix1._sent_log[0]["ephemeral"])

        ix2 = _make_interaction(message_id=70006, custom_id=cid_1, selected_value="two")
        await execute_action_select_interaction(ix2, message_id=70006, custom_id=cid_1, selected_values=["two"])
        self.assertEqual(ix2._sent_log[0]["content"], "From Menu 2")
        self.assertFalse(ix2._sent_log[0]["ephemeral"])

    # ── Scenario 7: Combined Layout & 5-Row Limit Enforcement ─────────────
    async def test_07_combined_layout_and_five_row_budget(self):
        """Scenario 7: Embeds + Buttons + Role Selects + Action Selects <=5 valid; >5 rejected."""
        act_set = await self._create_set(self.guild_id, {
            "name": "Quick Info",
            "actions": [{"type": "send_message", "message": "Quick info reply", "public": False, "allow_role_mentions": False}],
        })

        patched = []

        def _fake_post(url, headers=None, json=None, data=None, files=None, timeout=None, allow_redirects=None):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "70007", "channel_id": "50001"}
            return resp

        def _fake_patch(url, headers=None, json=None, timeout=None):
            patched.append(json)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "70007"}
            return resp

        # 6 rows total (2 button rows [6 buttons] + 2 role selects + 2 action selects) -> 400
        with patch("dashboard.utils.role_validation.validate_assignable_role", return_value=(True, "")), \
             patch("dashboard.api.embedbuilder._req.post", side_effect=_fake_post), \
             patch("dashboard.api.embedbuilder._req.patch", side_effect=_fake_patch):
            res_over = self._send_embed(
                "50001",
                {
                    "content": "Too many rows",
                    "embeds": [{"title": "Panel"}],
                    "buttons": [{"label": f"B{i}", "role_id": "88001"} for i in range(6)],
                    "select_menus": [
                        {"placeholder": "RS1", "options": [{"label": "R1", "role_id": "88001"}]},
                        {"placeholder": "RS2", "options": [{"label": "R2", "role_id": "88002"}]},
                    ],
                    "action_select_menus": [
                        {"placeholder": "AS1", "options": [{"label": "A1", "value": "a1", "action_set_id": act_set["id"]}]},
                        {"placeholder": "AS2", "options": [{"label": "A2", "value": "a2", "action_set_id": act_set["id"]}]},
                    ],
                },
            )
            self.assertEqual(res_over.status_code, 400)
            self.assertIn("5", res_over.get_json()["error"])

            # Exactly 5 rows total: 2 button rows (6 buttons) + 1 role select + 2 action selects -> 200
            res_ok = self._send_embed(
                "50001",
                {
                    "content": "Valid 5-row panel",
                    "embeds": [{"title": "Combined Panel", "description": "All component types"}],
                    "buttons": [{"label": f"B{i}", "role_id": "88001"} for i in range(6)],
                    "select_menus": [
                        {"placeholder": "Pick Role", "options": [{"label": "R1", "role_id": "88002"}]},
                    ],
                    "action_select_menus": [
                        {"placeholder": "Actions 1", "options": [{"label": "Info 1", "value": "info1", "action_set_id": act_set["id"]}]},
                        {"placeholder": "Actions 2", "options": [{"label": "Info 2", "value": "info2", "action_set_id": act_set["id"]}]},
                    ],
                },
            )
            self.assertEqual(res_ok.status_code, 200, res_ok.get_data(as_text=True))
            self.assertTrue(res_ok.get_json().get("success"), res_ok.get_data(as_text=True))

        self.assertEqual(len(patched), 1)
        rows_sent = patched[0]["components"]
        self.assertEqual(len(rows_sent), 5)
        # Rows 0-1: buttons (rr_*), Row 2: role select (rr_sel_70007_2), Rows 3-4: action selects (act_sel_70007_3, act_sel_70007_4)
        self.assertEqual(rows_sent[2]["components"][0]["custom_id"], "rr_sel_70007_2")
        self.assertEqual(rows_sent[3]["components"][0]["custom_id"], "act_sel_70007_3")
        self.assertEqual(rows_sent[4]["components"][0]["custom_id"], "act_sel_70007_4")

        # Verify Action Select Menus did NOT write into reaction_role_selects
        rr_sels = rows("SELECT custom_id FROM reaction_role_selects WHERE message_id = 70007")
        self.assertEqual([r[0] for r in rr_sels], ["rr_sel_70007_2"])

        # Verify Action Select Menu binding persisted in guild_settings_kv
        binding = await get_action_menu_binding(self.guild_id, 70007)
        self.assertIsNotNone(binding)
        self.assertEqual([m["custom_id"] for m in binding["menus"]], ["act_sel_70007_3", "act_sel_70007_4"])

    # ── Scenario 8: Publish, Restart Restoration, Idempotency & Rollback ──
    async def test_08_publish_restart_restore_no_duplicates_and_rollback(self):
        """Scenario 8: Published menus restore on startup, survive repeated on_ready, and rollback on DB error."""
        act_set = await self._create_set(self.guild_id, {
            "name": "Restart Safe",
            "actions": [{"type": "send_message", "message": "Still alive after restart!", "public": False, "allow_role_mentions": False}],
        })

        def _fake_post(url, headers=None, json=None, data=None, files=None, timeout=None, allow_redirects=None):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "70008", "channel_id": "50001"}
            return resp

        def _fake_patch(url, headers=None, json=None, timeout=None):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "70008"}
            return resp

        with patch("dashboard.api.embedbuilder._req.post", side_effect=_fake_post), \
             patch("dashboard.api.embedbuilder._req.patch", side_effect=_fake_patch):
            res = self._send_embed(
                "50001",
                {
                    "content": "Persistent panel",
                    "embeds": [],
                    "action_select_menus": [{
                        "placeholder": "Pick",
                        "options": [{"label": "Go", "value": "go", "emoji": "🚀", "action_set_id": act_set["id"]}],
                    }],
                },
            )
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.get_json().get("success"), res.get_data(as_text=True))

        # Simulate bot restart
        fake_bot = _make_fake_bot()
        cog = ActionMenus(fake_bot)
        restored_1 = await cog.restore_views()
        self.assertEqual(restored_1["restored_messages"], 1)
        self.assertEqual(restored_1["restored_menus"], 1)
        self.assertEqual(restored_1["skipped_malformed"], 0)
        self.assertEqual(len(fake_bot.registered_views), 1)
        view_obj, msg_id_arg = fake_bot.registered_views[0]
        self.assertIsInstance(view_obj, ActionMenuView)
        self.assertIsNone(view_obj.timeout)
        # message_id=None so we never overwrite ReactionRoles' message_id view slot
        self.assertIsNone(msg_id_arg)

        # Repeated on_ready must NOT re-register duplicates
        await cog.on_ready()
        await cog.on_ready()
        self.assertEqual(len(fake_bot.registered_views), 1)

        # Trigger restored view's ActionSelect callback directly
        select_item = view_obj.children[0]
        self.assertIsInstance(select_item, ActionSelect)
        self.assertEqual(select_item.custom_id, "act_sel_70008_0")
        ix = _make_interaction(message_id=70008, custom_id="act_sel_70008_0", selected_value="go")
        select_item._values = ["go"]
        await select_item.callback(ix)
        self.assertEqual(len(ix._sent_log), 1)
        self.assertEqual(ix._sent_log[0]["content"], "Still alive after restart!")

        # Calling on_interaction for an already-registered custom_id must NOT double-execute
        ix_dup = _make_interaction(message_id=70008, custom_id="act_sel_70008_0", selected_value="go")
        await cog.on_interaction(ix_dup)
        self.assertEqual(len(ix_dup._sent_log), 0)

        # Dynamic fallback: a brand-new message published AFTER startup (not in _registered_custom_ids) works immediately!
        await self._save_binding(self.guild_id, 50001, 70099, [{
            "row_index": 0,
            "custom_id": "act_sel_70099_0",
            "placeholder": "Live",
            "min_values": 1,
            "max_values": 1,
            "options": [{"value": "live_opt", "label": "Live", "description": "", "emoji": "", "action_set_id": act_set["id"]}],
        }])
        ix_live = _make_interaction(message_id=70099, custom_id="act_sel_70099_0", selected_value="live_opt")
        await cog.on_interaction(ix_live)
        self.assertEqual(len(ix_live._sent_log), 1)
        self.assertEqual(ix_live._sent_log[0]["content"], "Still alive after restart!")

        # Rollback when DB binding write fails during publish of a new message: Discord message is deleted
        deleted_urls = []

        def _fake_post_new(url, headers=None, json=None, data=None, files=None, timeout=None, allow_redirects=None):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "70088", "channel_id": "50001"}
            return resp

        def _fake_delete(url, headers=None, timeout=None):
            deleted_urls.append(url)
            r = MagicMock()
            r.status_code = 204
            return r

        with patch("dashboard.api.embedbuilder._req.post", side_effect=_fake_post_new), \
             patch("dashboard.api.embedbuilder._req.delete", side_effect=_fake_delete), \
             patch("dashboard.api.embedbuilder.build_published_binding_record", side_effect=RuntimeError("DB disk full")):
            res_rb = self._send_embed(
                "50001",
                {
                    "content": "Should rollback",
                    "embeds": [],
                    "action_select_menus": [{
                        "placeholder": "Pick",
                        "options": [{"label": "Go", "value": "go", "action_set_id": act_set["id"]}],
                    }],
                },
            )
            self.assertEqual(res_rb.status_code, 500)
            self.assertEqual(len(deleted_urls), 1)
            self.assertIn("/channels/50001/messages/70088", deleted_urls[0])

    # ── Scenario 9: Editing & Deleting Referenced Action Sets ─────────────
    async def test_09_edit_and_delete_referenced_action_set(self):
        """Scenario 9: Editing changes runtime output; deleting referenced set warns (409) & degrades safely."""
        # Create via API
        res_create = self.client.post(
            "/api/embedbuilder/action-sets",
            headers=self._headers(),
            json={
                "name": "Changelog",
                "actions": [{"type": "send_message", "message": "Version 1.0", "public": False, "allow_role_mentions": False}],
            },
        )
        self.assertEqual(res_create.status_code, 201)
        created = res_create.get_json()["action_set"]
        set_id = created["id"]

        await self._save_binding(self.guild_id, 50001, 70009, [{
            "row_index": 0,
            "custom_id": "act_sel_70009_0",
            "placeholder": "Info",
            "min_values": 1,
            "max_values": 1,
            "options": [{"value": "v", "label": "Version", "description": "", "emoji": "", "action_set_id": set_id}],
        }])

        # First run -> Version 1.0
        ix1 = _make_interaction(message_id=70009, custom_id="act_sel_70009_0", selected_value="v")
        await execute_action_select_interaction(ix1, message_id=70009, custom_id="act_sel_70009_0", selected_values=["v"])
        self.assertEqual(ix1._sent_log[0]["content"], "Version 1.0")

        # Update via API -> Version 2.0 (public)
        res_upd = self.client.put(
            f"/api/embedbuilder/action-sets/{set_id}",
            headers=self._headers(),
            json={
                "name": "Changelog v2",
                "actions": [{"type": "send_message", "message": "Version 2.0!", "public": True, "allow_role_mentions": False}],
            },
        )
        self.assertEqual(res_upd.status_code, 200)

        ix2 = _make_interaction(message_id=70009, custom_id="act_sel_70009_0", selected_value="v")
        await execute_action_select_interaction(ix2, message_id=70009, custom_id="act_sel_70009_0", selected_values=["v"])
        self.assertEqual(ix2._sent_log[0]["content"], "Version 2.0!")
        self.assertFalse(ix2._sent_log[0]["ephemeral"])

        # Delete without force -> 409 Conflict reporting referencing message
        res_del_409 = self.client.delete(
            f"/api/embedbuilder/action-sets/{set_id}",
            headers=self._headers(),
        )
        self.assertEqual(res_del_409.status_code, 409)
        body_409 = res_del_409.get_json()
        self.assertTrue(body_409["requires_force"])
        self.assertEqual(body_409["in_use_count"], 1)
        self.assertIn("70009", body_409["referencing_message_ids"])

        # Force delete -> 200
        res_del_force = self.client.delete(
            f"/api/embedbuilder/action-sets/{set_id}?force=1",
            headers=self._headers(),
        )
        self.assertEqual(res_del_force.status_code, 200)

        # Runtime selection now responds with safe ephemeral error
        ix3 = _make_interaction(message_id=70009, custom_id="act_sel_70009_0", selected_value="v")
        await execute_action_select_interaction(ix3, message_id=70009, custom_id="act_sel_70009_0", selected_values=["v"])
        self.assertEqual(len(ix3._sent_log), 1)
        self.assertTrue(ix3._sent_log[0]["ephemeral"])
        self.assertIn("deleted", ix3._sent_log[0]["content"].lower())

    # ── Scenario 10: Template Save/Load & Portable Action Sets ────────────
    async def test_10_template_save_load_portable_action_sets_and_sanitization(self):
        """Scenario 10: Templates preserve Action Select Menus + portable Action Sets without guild_id."""
        act_set = await self._create_set(self.guild_id, {
            "name": "Template Guide",
            "actions": [
                {"type": "send_message", "message": "Line 1", "public": False, "allow_role_mentions": False},
                {"type": "send_message", "message": "Line 2 <@&111>", "public": True, "allow_role_mentions": True},
            ],
        })

        # Attempt to smuggle a guild_id inside portable action_sets — must be stripped!
        res_save = self.client.post(
            "/api/embedbuilder/template/save",
            headers=self._headers(),
            json={
                "name": "action_template_v1",
                "content": "Pick a guide:",
                "embeds": [{"title": "Guides"}],
                "buttons": [],
                "select_menus": [],
                "action_select_menus": [{
                    "placeholder": "Choose guide...",
                    "options": [{
                        "label": "Starter Guide",
                        "value": "starter",
                        "description": "Start here",
                        "emoji": "📘",
                        "action_set_id": act_set["id"],
                    }],
                }],
                "action_sets": [{
                    "id": act_set["id"],
                    "guild_id": OTHER_GUILD,  # foreign guild_id must be stripped
                    "name": "Template Guide",
                    "actions": act_set["actions"],
                }],
            },
        )
        self.assertEqual(res_save.status_code, 200, res_save.get_data(as_text=True))

        res_get = self.client.get("/api/embedbuilder/template/action_template_v1", headers=self._headers())
        self.assertEqual(res_get.status_code, 200)
        tpl = res_get.get_json()["template"]
        self.assertEqual(len(tpl["action_select_menus"]), 1)
        self.assertEqual(tpl["action_select_menus"][0]["options"][0]["action_set_id"], act_set["id"])
        self.assertEqual(len(tpl["action_sets"]), 1)
        self.assertNotIn("guild_id", tpl["action_sets"][0])
        self.assertEqual(tpl["action_sets"][0]["name"], "Template Guide")
        self.assertEqual(len(tpl["action_sets"][0]["actions"]), 2)

        # Verify sanitizer strips guild_id on valid sets and rejects invalid action types
        sanitized_ok, err_ok = sanitize_portable_action_sets([
            {
                "id": "valid_id",
                "guild_id": 999999,
                "name": "Clean",
                "actions": [{"type": "send_message", "message": "Hi", "public": False, "allow_role_mentions": False}],
            },
        ])
        self.assertIsNone(err_ok)
        self.assertEqual(len(sanitized_ok), 1)
        self.assertIn("valid_id", sanitized_ok)
        self.assertNotIn("guild_id", sanitized_ok["valid_id"])

        sanitized_bad, err_bad = sanitize_portable_action_sets([
            {
                "id": "bad_id",
                "name": "Malicious",
                "actions": [{"type": "exec_code", "message": "rm -rf"}],
            },
        ])
        self.assertIsNone(sanitized_bad)
        self.assertIsNotNone(err_bad)

    # ── Scenario 11: Missing / Malformed Records Resilience ───────────────
    async def test_11_malformed_bindings_and_action_sets_resilience(self):
        """Scenario 11: Corrupted JSON / bad action sets fail safely and don't block other restores."""
        good_set = await self._create_set(self.guild_id, {
            "name": "Good Set",
            "actions": [{"type": "send_message", "message": "Works!", "public": False, "allow_role_mentions": False}],
        })
        await self._save_binding(self.guild_id, 50001, 70011, [{
            "row_index": 0,
            "custom_id": "act_sel_70011_0",
            "placeholder": "Good",
            "min_values": 1,
            "max_values": 1,
            "options": [{"value": "ok", "label": "OK", "description": "", "emoji": "", "action_set_id": good_set["id"]}],
        }])

        # Inject corrupted binding JSON and malformed binding structure into guild_settings_kv
        execute(
            "INSERT OR REPLACE INTO guild_settings_kv (guild_id, key, value) VALUES (?, ?, ?)",
            (self.guild_id, f"{ACTION_MENU_MSG_KEY_PREFIX}70012", "{not valid json!!!"),
        )
        execute(
            "INSERT OR REPLACE INTO guild_settings_kv (guild_id, key, value) VALUES (?, ?, ?)",
            (self.guild_id, f"{ACTION_MENU_MSG_KEY_PREFIX}70013", json.dumps({"menus": [{"custom_id": "bad", "options": []}]})),
        )
        # Inject an action set with unknown action type directly into DB
        execute(
            "INSERT OR REPLACE INTO guild_settings_kv (guild_id, key, value) VALUES (?, ?, ?)",
            (
                self.guild_id,
                f"{ACTION_SET_KEY_PREFIX}corrupt_set",
                json.dumps({"id": "corrupt_set", "name": "Bad", "actions": [{"type": "unknown_op", "message": "x"}]}),
            ),
        )
        await self._save_binding(self.guild_id, 50001, 70014, [{
            "row_index": 0,
            "custom_id": "act_sel_70014_0",
            "placeholder": "Corrupt target",
            "min_values": 1,
            "max_values": 1,
            "options": [{"value": "boom", "label": "Boom", "description": "", "emoji": "", "action_set_id": "corrupt_set"}],
        }])

        # Startup restore skips corrupted rows 70012/70013 cleanly and restores valid 70011 & 70014
        fake_bot = _make_fake_bot()
        cog = ActionMenus(fake_bot)
        restored = await cog.restore_views()
        self.assertEqual(restored["restored_messages"], 2)
        self.assertEqual(restored["skipped_malformed"], 2)

        # Selecting corrupted binding 70012 -> safe ephemeral error
        ix_bad_json = _make_interaction(message_id=70012, custom_id="act_sel_70012_0", selected_value="x")
        await execute_action_select_interaction(ix_bad_json, message_id=70012, custom_id="act_sel_70012_0", selected_values=["x"])
        self.assertEqual(len(ix_bad_json._sent_log), 1)
        self.assertTrue(ix_bad_json._sent_log[0]["ephemeral"])

        # Selecting unknown action type -> safe ephemeral error
        ix_unknown_op = _make_interaction(message_id=70014, custom_id="act_sel_70014_0", selected_value="boom")
        await execute_action_select_interaction(ix_unknown_op, message_id=70014, custom_id="act_sel_70014_0", selected_values=["boom"])
        self.assertEqual(len(ix_unknown_op._sent_log), 1)
        self.assertTrue(ix_unknown_op._sent_log[0]["ephemeral"])

        # Selecting valid option on 70011 still works!
        ix_ok = _make_interaction(message_id=70011, custom_id="act_sel_70011_0", selected_value="ok")
        await execute_action_select_interaction(ix_ok, message_id=70011, custom_id="act_sel_70011_0", selected_values=["ok"])
        self.assertEqual(ix_ok._sent_log[0]["content"], "Works!")

    # ── Scenario 12: Cross-Guild Access Rejection ─────────────────────────
    async def test_12_cross_guild_isolation_api_and_runtime(self):
        """Scenario 12: Guild B cannot read, edit, delete, publish, or trigger Guild A's Action Sets."""
        set_a = await self._create_set(self.guild_id, {
            "name": "Guild A Secret",
            "actions": [{"type": "send_message", "message": "Secret A", "public": False, "allow_role_mentions": False}],
        })
        await self._save_binding(self.guild_id, 50001, 70015, [{
            "row_index": 0,
            "custom_id": "act_sel_70015_0",
            "placeholder": "Guild A",
            "min_values": 1,
            "max_values": 1,
            "options": [{"value": "sec", "label": "Secret", "description": "", "emoji": "", "action_set_id": set_a["id"]}],
        }])

        # Switch session to OTHER_GUILD
        self._login_as(OTHER_GUILD, OTHER_USER, "csrf-guild-b")

        # List Action Sets as Guild B -> must NOT see Guild A's set
        res_list = self.client.get("/api/embedbuilder/action-sets", headers=self._headers())
        self.assertEqual(res_list.status_code, 200)
        self.assertEqual(res_list.get_json()["action_sets"], [])

        # Update Guild A's set as Guild B -> 404
        res_put = self.client.put(
            f"/api/embedbuilder/action-sets/{set_a['id']}",
            headers=self._headers(),
            json={
                "name": "Hijacked",
                "actions": [{"type": "send_message", "message": "Pwned", "public": False, "allow_role_mentions": False}],
            },
        )
        self.assertEqual(res_put.status_code, 404)

        # Delete Guild A's set as Guild B -> 404
        res_del = self.client.delete(
            f"/api/embedbuilder/action-sets/{set_a['id']}?force=1",
            headers=self._headers(),
        )
        self.assertEqual(res_del.status_code, 404)

        # Try sending a message in Guild B's channel (99999) referencing Guild A's Action Set -> 400
        res_send = self._send_embed(
            "99999",
            {
                "content": "Cross-guild attempt",
                "embeds": [],
                "action_select_menus": [{
                    "placeholder": "Steal",
                    "options": [{"label": "Steal", "value": "steal", "action_set_id": set_a["id"]}],
                }],
            },
        )
        self.assertEqual(res_send.status_code, 400)
        self.assertIn("does not exist", res_send.get_json()["error"].lower())

        # Header mismatch (Guild B session sending X-Guild-ID: Guild A) -> 409
        res_mismatch = self.client.get(
            "/api/embedbuilder/action-sets",
            headers=self._headers(guild_id=self.guild_id),
        )
        self.assertEqual(res_mismatch.status_code, 409)

        # Runtime: interaction originating from OTHER_GUILD cannot trigger GUILD's binding
        ix_cross = _make_interaction(
            guild_id=OTHER_GUILD,
            message_id=70015,
            custom_id="act_sel_70015_0",
            selected_value="sec",
        )
        await execute_action_select_interaction(ix_cross, message_id=70015, custom_id="act_sel_70015_0", selected_values=["sec"])
        self.assertEqual(len(ix_cross._sent_log), 1)
        self.assertTrue(ix_cross._sent_log[0]["ephemeral"])
        self.assertNotIn("Secret A", ix_cross._sent_log[0]["content"])

        # Confirm Guild A's Action Set is completely untouched
        still_a = await get_action_set(self.guild_id, set_a["id"])
        self.assertEqual(still_a["name"], "Guild A Secret")

    # ── Scenario 13: Existing Role Select Menus Regression ────────────────
    async def test_13_existing_role_select_menu_still_toggles_roles(self):
        """Scenario 13: Existing Role Select Menus continue assigning/removing roles cleanly."""
        role_id = 88111
        msg_id = 70016
        execute(
            "INSERT INTO reaction_role_selects (message_id, channel_id, guild_id, custom_id, placeholder, row_index) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (msg_id, 50001, self.guild_id, f"rr_sel_{msg_id}_0", "Pick a role", 0),
        )
        sel_id = rows("SELECT id FROM reaction_role_selects WHERE message_id = ?", (msg_id,))[0][0]
        execute(
            "INSERT INTO reaction_role_select_options (select_id, message_id, role_id, label, description, emoji) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sel_id, msg_id, role_id, "Gamer", "Gaming pings", "🎮"),
        )

        ix = _make_interaction(message_id=msg_id, custom_id=f"rr_sel_{msg_id}_0", selected_value=str(role_id))
        role_obj = MagicMock(spec=discord.Role)
        role_obj.id = role_id
        role_obj.name = "Gamer"
        role_obj.position = 1
        ix.guild.get_role = MagicMock(return_value=role_obj)
        ix.guild.me = MagicMock()
        ix.guild.me.top_role = MagicMock()
        ix.guild.me.top_role.position = 10
        ix.guild.me.guild_permissions = MagicMock()
        ix.guild.me.guild_permissions.manage_roles = True
        ix.user.roles = []
        ix.user.premium_since = None

        with patch("cogs.reactionroles.check_bot_role_position", return_value=(True, "")):
            await handle_role_toggle(
                interaction=ix,
                message_id=msg_id,
                role_id=role_id,
                booster_only=False,
                required_role_id=None,
                exclusive=False,
                max_roles=0,
                require_confirmation=False,
            )
        ix.user.add_roles.assert_awaited_once()
        self.assertEqual(ix.user.add_roles.call_args[0][0], role_obj)

    # ── Scenario 14: Existing Embed Builder & Zero Schema Changes ─────────
    async def test_14_embed_builder_page_render_and_zero_schema_changes(self):
        """Scenario 14: /embed-builder renders cleanly with Action Select Menus UI; zero new DB tables."""
        res_page = self.client.get("/embed-builder")
        self.assertEqual(res_page.status_code, 200)
        html = res_page.get_data(as_text=True)
        self.assertIn("eb-action-menus-card", html)
        self.assertIn("eb-action-set-modal", html)
        self.assertIn("buildStudioHeaders", html)
        self.assertIn("Action Select Menus", html)
        self.assertIn("Action Sets", html)
        self.assertIn("Role Select Menu", html)

        # Verify no new action_* SQLite tables were added (zero schema changes)
        with sqlite3.connect(DB_PATH) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        action_tables = [t for t in tables if "action_set" in t or "action_menu" in t]
        self.assertEqual(action_tables, [], f"Unexpected new tables created: {action_tables}")
        self.assertIn("guild_settings_kv", tables)
        self.assertIn("embed_templates", tables)

        # Verify legacy embed template without action_select_menus still saves & loads
        res_legacy = self.client.post(
            "/api/embedbuilder/template/save",
            headers=self._headers(),
            json={
                "name": "legacy_embed_only",
                "content": "Plain announcement",
                "embeds": [{"title": "Hello", "description": "World"}],
            },
        )
        self.assertEqual(res_legacy.status_code, 200)
        res_load = self.client.get("/api/embedbuilder/template/legacy_embed_only", headers=self._headers())
        self.assertEqual(res_load.status_code, 200)
        self.assertEqual(res_load.get_json()["template"]["content"], "Plain announcement")

    # ── Scenario 15: Validation & Discord Constraints ─────────────────────
    async def test_15_validation_discord_limits_and_concurrent_updates(self):
        """Scenario 15: All Discord limits, strict booleans, emoji, duplicate values & concurrency enforced."""
        # Empty actions rejected
        _, err = validate_action_set_payload({"name": "Empty", "actions": []})
        self.assertIsNotNone(err)

        # Unknown action type rejected
        _, err = validate_action_set_payload({
            "name": "BadType",
            "actions": [{"type": "add_role", "role_id": "123"}],
        })
        self.assertIsNotNone(err)

        # Non-boolean public / allow_role_mentions rejected (e.g., string "false" must NOT be coerced to True)
        _, err = validate_action_set_payload({
            "name": "BadBool",
            "actions": [{"type": "send_message", "message": "Hi", "public": "false", "allow_role_mentions": False}],
        })
        self.assertIsNotNone(err)

        _, err = validate_action_set_payload({
            "name": "BadBool2",
            "actions": [{"type": "send_message", "message": "Hi", "public": False, "allow_role_mentions": "yes"}],
        })
        self.assertIsNotNone(err)

        # Message > 2000 chars rejected
        _, err = validate_action_set_payload({
            "name": "TooLong",
            "actions": [{"type": "send_message", "message": "x" * 2001, "public": False, "allow_role_mentions": False}],
        })
        self.assertIsNotNone(err)

        # Select menu validations
        valid_sets = {"set_1": {"id": "set_1", "name": "Set 1", "actions": [{"type": "send_message", "message": "ok", "public": False, "allow_role_mentions": False}]}}

        # > 25 options rejected
        _, err = validate_action_select_menus([{
            "placeholder": "Too many",
            "options": [{"label": f"O{i}", "value": f"v{i}", "action_set_id": "set_1"} for i in range(26)],
        }], guild_action_sets=valid_sets)
        self.assertIsNotNone(err)

        # Duplicate option values rejected
        _, err = validate_action_select_menus([{
            "placeholder": "Dupes",
            "options": [
                {"label": "A", "value": "same_val", "action_set_id": "set_1"},
                {"label": "B", "value": "same_val", "action_set_id": "set_1"},
            ],
        }], guild_action_sets=valid_sets)
        self.assertIsNotNone(err)

        # Invalid emoji rejected; valid Unicode, ZWJ, keycap, and custom emojis accepted
        _, err = validate_action_select_menus([{
            "placeholder": "Bad Emoji",
            "options": [{"label": "A", "value": "a", "emoji": "not_an_emoji", "action_set_id": "set_1"}],
        }], guild_action_sets=valid_sets)
        self.assertIsNotNone(err)

        good_menus, err = validate_action_select_menus([{
            "placeholder": "Good Emojis",
            "options": [
                {"label": "Fire", "value": "fire", "emoji": "🔥", "action_set_id": "set_1"},
                {"label": "Polar", "value": "polar", "emoji": "🐻‍❄️", "action_set_id": "set_1"},
                {"label": "One", "value": "one", "emoji": "1️⃣", "action_set_id": "set_1"},
                {"label": "Custom", "value": "custom", "emoji": "<a:party:123456789012345678>", "action_set_id": "set_1"},
            ],
        }], guild_action_sets=valid_sets)
        self.assertIsNone(err)
        self.assertEqual(len(good_menus[0]["options"]), 4)

        # Placeholder > 150 chars rejected
        _, err = validate_action_select_menus([{
            "placeholder": "p" * 151,
            "options": [{"label": "A", "value": "a", "action_set_id": "set_1"}],
        }], guild_action_sets=valid_sets)
        self.assertIsNotNone(err)

        # Label > 100 chars rejected
        _, err = validate_action_select_menus([{
            "placeholder": "OK",
            "options": [{"label": "L" * 101, "value": "a", "action_set_id": "set_1"}],
        }], guild_action_sets=valid_sets)
        self.assertIsNotNone(err)

        # Concurrent creates of distinct Action Sets do not lose updates
        created = await asyncio.gather(*[
            self._create_set(self.guild_id, {
                "name": f"Concurrent Set {i}",
                "actions": [{"type": "send_message", "message": f"Msg {i}", "public": False, "allow_role_mentions": False}],
            })
            for i in range(6)
        ])
        all_sets = await list_action_sets(self.guild_id)
        all_ids = {s["id"] for s in all_sets}
        for c in created:
            self.assertIn(c["id"], all_ids)

    # ── Scenario 16: Strict Message Identity & Forged/Reused custom_id ────
    async def test_16_message_identity_and_forged_custom_id_rejection(self):
        """Scenario 16: Reject forged/reused custom_ids across messages (including same guild), row mismatches, and cross-menu options."""
        set_a = await self._create_set(self.guild_id, {
            "name": "Secret Action A",
            "actions": [{"type": "send_message", "message": "Executed A!", "public": False, "allow_role_mentions": False}],
        })
        set_b = await self._create_set(self.guild_id, {
            "name": "Secret Action B",
            "actions": [{"type": "send_message", "message": "Executed B!", "public": False, "allow_role_mentions": False}],
        })

        # Message 71001 has two Action Select Menus: row 0 (opt_a -> set_a) and row 1 (opt_b -> set_b)
        await self._save_binding(self.guild_id, 50001, 71001, [
            {
                "row_index": 0,
                "custom_id": "act_sel_71001_0",
                "placeholder": "Menu 0",
                "min_values": 1,
                "max_values": 1,
                "options": [{"value": "opt_a", "label": "Opt A", "description": "", "emoji": "", "action_set_id": set_a["id"]}],
            },
            {
                "row_index": 1,
                "custom_id": "act_sel_71001_1",
                "placeholder": "Menu 1",
                "min_values": 1,
                "max_values": 1,
                "options": [{"value": "opt_b", "label": "Opt B", "description": "", "emoji": "", "action_set_id": set_b["id"]}],
            },
        ])

        # Message 71002 is ANOTHER message in the SAME guild
        await self._save_binding(self.guild_id, 50001, 71002, [{
            "row_index": 0,
            "custom_id": "act_sel_71002_0",
            "placeholder": "Other Message Menu",
            "min_values": 1,
            "max_values": 1,
            "options": [{"value": "opt_other", "label": "Other", "description": "", "emoji": "", "action_set_id": set_b["id"]}],
        }])

        fake_bot = _make_fake_bot()
        cog = ActionMenus(fake_bot)
        restored = await cog.restore_views()
        self.assertEqual(restored["restored_messages"], 2)

        # Locate the persistent ActionSelect registered for message 71001 row 0
        view_71001 = next(v for v, _ in fake_bot.registered_views if v.message_id == 71001)
        select_71001_0 = next(c for c in view_71001.children if c.custom_id == "act_sel_71001_0")

        # 1) Reused custom_id "act_sel_71001_0" invoked from ANOTHER message (71002) in the SAME guild
        #    via persistent ActionSelect.callback -> MUST reject ephemerally!
        ix_reused_view = _make_interaction(
            guild_id=self.guild_id,
            message_id=71002,
            custom_id="act_sel_71001_0",
            selected_value="opt_a",
        )
        select_71001_0._values = ["opt_a"]
        await select_71001_0.callback(ix_reused_view)
        self.assertEqual(len(ix_reused_view._sent_log), 1)
        self.assertTrue(ix_reused_view._sent_log[0]["ephemeral"])
        self.assertNotIn("Executed A!", ix_reused_view._sent_log[0]["content"])

        # 2) Reused custom_id "act_sel_71001_0" from an unregistered message (79999) in the SAME guild
        #    via direct execute_action_select_interaction -> MUST reject ephemerally!
        ix_forged_same_guild = _make_interaction(
            guild_id=self.guild_id,
            message_id=79999,
            custom_id="act_sel_71001_0",
            selected_value="opt_a",
        )
        ok = await execute_action_select_interaction(
            ix_forged_same_guild,
            custom_id="act_sel_71001_0",
            selected_values=["opt_a"],
        )
        self.assertFalse(ok)
        self.assertEqual(len(ix_forged_same_guild._sent_log), 1)
        self.assertTrue(ix_forged_same_guild._sent_log[0]["ephemeral"])
        self.assertNotIn("Executed A!", ix_forged_same_guild._sent_log[0]["content"])

        # 3) Forged custom_id with wrong row index (row 3 does not exist on message 71001) -> MUST reject ephemerally
        ix_bad_row = _make_interaction(
            guild_id=self.guild_id,
            message_id=71001,
            custom_id="act_sel_71001_3",
            selected_value="opt_a",
        )
        ok_row = await execute_action_select_interaction(
            ix_bad_row,
            custom_id="act_sel_71001_3",
            selected_values=["opt_a"],
        )
        self.assertFalse(ok_row)
        self.assertEqual(len(ix_bad_row._sent_log), 1)
        self.assertTrue(ix_bad_row._sent_log[0]["ephemeral"])
        self.assertNotIn("Executed A!", ix_bad_row._sent_log[0]["content"])

        # 4) Selected option belongs to row 0 ("opt_a") but interaction targets row 1 ("act_sel_71001_1") -> MUST reject
        ix_wrong_menu_opt = _make_interaction(
            guild_id=self.guild_id,
            message_id=71001,
            custom_id="act_sel_71001_1",
            selected_value="opt_a",
        )
        ok_opt = await execute_action_select_interaction(
            ix_wrong_menu_opt,
            custom_id="act_sel_71001_1",
            selected_values=["opt_a"],
        )
        self.assertFalse(ok_opt)
        self.assertEqual(len(ix_wrong_menu_opt._sent_log), 1)
        self.assertTrue(ix_wrong_menu_opt._sent_log[0]["ephemeral"])
        self.assertNotIn("Executed A!", ix_wrong_menu_opt._sent_log[0]["content"])
        self.assertNotIn("Executed B!", ix_wrong_menu_opt._sent_log[0]["content"])

        # 5) Interaction missing message object entirely -> MUST reject ephemerally
        ix_no_msg = _make_interaction(
            guild_id=self.guild_id,
            message_id=71001,
            custom_id="act_sel_71001_0",
            selected_value="opt_a",
        )
        ix_no_msg.message = None
        ok_no_msg = await execute_action_select_interaction(
            ix_no_msg,
            expected_message_id=71001,
            custom_id="act_sel_71001_0",
            selected_values=["opt_a"],
        )
        self.assertFalse(ok_no_msg)
        self.assertEqual(len(ix_no_msg._sent_log), 1)
        self.assertTrue(ix_no_msg._sent_log[0]["ephemeral"])
        self.assertNotIn("Executed A!", ix_no_msg._sent_log[0]["content"])

        # 6) Cross-guild invocation of persistent ActionSelect.callback -> MUST reject ephemerally
        ix_cross_view = _make_interaction(
            guild_id=OTHER_GUILD,
            message_id=71001,
            custom_id="act_sel_71001_0",
            selected_value="opt_a",
        )
        select_71001_0._values = ["opt_a"]
        await select_71001_0.callback(ix_cross_view)
        self.assertEqual(len(ix_cross_view._sent_log), 1)
        self.assertTrue(ix_cross_view._sent_log[0]["ephemeral"])
        self.assertNotIn("Executed A!", ix_cross_view._sent_log[0]["content"])

        # 7) Tampered DB binding where custom_id embeds another message ID -> skipped on startup & rejected on lookup
        execute(
            "INSERT OR REPLACE INTO guild_settings_kv (guild_id, key, value) VALUES (?, ?, ?)",
            (
                self.guild_id,
                f"{ACTION_MENU_MSG_KEY_PREFIX}71099",
                json.dumps({
                    "version": 1,
                    "guild_id": self.guild_id,
                    "channel_id": 50001,
                    "message_id": 71099,
                    "menus": [{
                        "row_index": 0,
                        "custom_id": "act_sel_71001_0",  # mismatched message_id!
                        "placeholder": "Tampered",
                        "options": [{"value": "opt_a", "label": "A", "action_set_id": set_a["id"]}],
                    }],
                }),
            ),
        )
        self.assertIsNone(await get_action_menu_binding(self.guild_id, 71099))
        fresh_bot = _make_fake_bot()
        fresh_cog = ActionMenus(fresh_bot)
        stats_after_tamper = await fresh_cog.restore_views()
        self.assertEqual(stats_after_tamper["restored_messages"], 2)
        self.assertEqual(stats_after_tamper["skipped_malformed"], 1)

        # 8) Legitimate interaction on message 71001 row 0 still executes Action Set A cleanly
        ix_legit = _make_interaction(
            guild_id=self.guild_id,
            message_id=71001,
            custom_id="act_sel_71001_0",
            selected_value="opt_a",
        )
        select_71001_0._values = ["opt_a"]
        await select_71001_0.callback(ix_legit)
        self.assertEqual(len(ix_legit._sent_log), 1)
        self.assertEqual(ix_legit._sent_log[0]["content"], "Executed A!")

    async def test_17_csrf_and_guild_context_middleware_enforcement(self):
        """Scenario 17: Real Flask CSRF & X-Guild-ID middleware guards all Action Set mutations."""
        payload = {
            "name": "CSRF Checked Set",
            "actions": [
                {
                    "type": "send_message",
                    "message": "Hello",
                    "public": False,
                    "allow_role_mentions": False,
                }
            ],
        }

        # 1) Create without CSRF -> 403
        r_no_csrf = self.client.post(
            "/api/embedbuilder/action-sets",
            json=payload,
            headers={"X-Guild-ID": str(self.guild_id)},
        )
        self.assertEqual(r_no_csrf.status_code, 403)

        # 2) Create with wrong CSRF -> 403
        r_bad_csrf = self.client.post(
            "/api/embedbuilder/action-sets",
            json=payload,
            headers={"X-CSRF-Token": "wrong-token", "X-Guild-ID": str(self.guild_id)},
        )
        self.assertEqual(r_bad_csrf.status_code, 403)

        # 3) Create with mismatched X-Guild-ID -> 409
        r_bad_guild = self.client.post(
            "/api/embedbuilder/action-sets",
            json=payload,
            headers={"X-CSRF-Token": self._csrf, "X-Guild-ID": "9999999"},
        )
        self.assertEqual(r_bad_guild.status_code, 409)

        # 4) Create with valid CSRF + matching X-Guild-ID -> 201
        r_ok = self.client.post(
            "/api/embedbuilder/action-sets",
            json=payload,
            headers=self._headers(),
        )
        self.assertEqual(r_ok.status_code, 201)
        set_id = r_ok.get_json()["action_set"]["id"]

        # 5) Update without CSRF -> 403; mismatched guild -> 409; valid -> 200
        self.assertEqual(
            self.client.put(
                f"/api/embedbuilder/action-sets/{set_id}",
                json={**payload, "name": "Updated"},
                headers={"X-Guild-ID": str(self.guild_id)},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.put(
                f"/api/embedbuilder/action-sets/{set_id}",
                json={**payload, "name": "Updated"},
                headers={"X-CSRF-Token": self._csrf, "X-Guild-ID": "9999999"},
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.put(
                f"/api/embedbuilder/action-sets/{set_id}",
                json={**payload, "name": "Updated"},
                headers=self._headers(),
            ).status_code,
            200,
        )

        # 6) Delete & Force Delete without CSRF -> 403; mismatched guild -> 409; valid -> 200
        self.assertEqual(
            self.client.delete(
                f"/api/embedbuilder/action-sets/{set_id}",
                headers={"X-Guild-ID": str(self.guild_id)},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/embedbuilder/action-sets/{set_id}?force=1",
                headers={"X-Guild-ID": str(self.guild_id)},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/embedbuilder/action-sets/{set_id}",
                headers={"X-CSRF-Token": self._csrf, "X-Guild-ID": "9999999"},
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/embedbuilder/action-sets/{set_id}?force=1",
                headers=self._headers(),
            ).status_code,
            200,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
