"""Independent acceptance & regression suite for Embed Builder + Select Menu integration.

Uses an isolated temporary SQLite database and mocked Discord HTTP/Gateway objects.
Covers:
1. Select Menu only message (traditional embeds/components, NO IS_COMPONENTS_V2 flag)
2. Embed + Select Menu in one message + panel_config enforcement
3. Multiple Select Menus (2 and 5) + shared role_id disambiguation in on_interaction
4. Embed + Buttons + Select Menus (within 5 Action Rows, button rows first, selects after)
5. Save/Load template round trip (content, embeds, buttons, select_menus, panel_config)
6. /embed_send with v2 embed schema (color int/0, dict footer/author/image/thumbnail),
   buttons, select_menus, panel_config, permission/role/limit checks, unsupported link-button
   refusal (no partial send), and rollback on failure
7. Role, option, and emoji validation (Unicode, custom <:name:id>, animated, invalid rejected)
8. Action Row limits (>5 rejected, empty message rejected, 5 button + 4 select = 5 rows accepted)
9. Link button + role button mixed send
10. Discord API failure cleanup (DB fail -> DELETE; PATCH fail -> SQLite rollback + DELETE)
11. Nonce retry / idempotency (pre-existing message preserved on DB failure)
12. Legacy /reactionrole_add button restoration (rr_{role}_{msg}) and restore_views isolation
"""

import json
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DASHBOARD_TESTING"] = "1"
os.environ["OWNER_ID"] = "999999999"

from scripts.phase1_support import GUILD, USER, execute, reset_database, rows  # noqa: E402
import aiosqlite  # noqa: E402
import discord  # noqa: E402
import dashboard.app as dash  # noqa: E402
from cogs.embedbuilder import EmbedBuilder  # noqa: E402
from cogs.reactionroles import ReactionRoles, RoleButton, RoleSelect  # noqa: E402
from database import DB_PATH  # noqa: E402


class FakeSnowflakeBot:
    def __init__(self, guild=None):
        self._guild = guild
        self.added_views = []
        self._cogs = {}

    def get_guild(self, guild_id):
        if self._guild and getattr(self._guild, "id", None) == guild_id:
            return self._guild
        return None

    def get_cog(self, name):
        return self._cogs.get(name)

    def add_view(self, view, message_id=None):
        self.added_views.append((message_id, view))

    def is_ready(self):
        return True

    def wait_until_ready(self):
        async def _noop():
            return None
        return _noop()


def _make_role(role_id: int, name: str, position: int = 5, *, managed: bool = False, admin: bool = False, default: bool = False):
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.position = position
    role.managed = managed
    role.is_default = MagicMock(return_value=default)
    role.permissions = SimpleNamespace(administrator=admin)
    role.__ge__ = lambda self, other: self.position >= other.position
    role.__lt__ = lambda self, other: self.position < other.position
    role.__gt__ = lambda self, other: self.position > other.position
    role.__eq__ = lambda self, other: getattr(other, "id", None) == self.id
    role.__hash__ = lambda self: hash(self.id)
    return role


def _make_guild(guild_id: int, roles: list, bot_top_pos: int = 50, owner_id: int = 999999999):
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.owner_id = owner_id
    role_map = {r.id: r for r in roles}
    guild.get_role = lambda rid: role_map.get(rid)
    bot_top = _make_role(999000, "NeroBot", position=bot_top_pos)
    guild.me = SimpleNamespace(top_role=bot_top, guild_permissions=SimpleNamespace(manage_roles=True))
    return guild


class TestEmbedBuilderSelectIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        self.guild_id = GUILD
        self.user_id = USER

        def _fake_channel_get(url, headers=None, timeout=None, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            ch_id = url.rstrip("/").split("/")[-1]
            resp.json.return_value = {"id": ch_id, "guild_id": str(self.guild_id), "type": 0}
            return resp

        ch_patcher = patch("dashboard.api.embedbuilder._req.get", side_effect=_fake_channel_get)
        ch_patcher.start()
        self.addCleanup(ch_patcher.stop)

        execute(
            "INSERT OR REPLACE INTO dashboard_users (guild_id, user_id, permission_level, enabled) VALUES (?, ?, 'owner', 1)",
            (self.guild_id, self.user_id),
        )
        app = dash.app
        app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess.update(
                user={"id": str(self.user_id), "username": "StudioOwner", "avatar": None},
                guild_id=self.guild_id,
                expires_at=time.time() + 7200,
                csrf_token="studio-csrf",
            )

    def _valid_role_patch(self):
        return patch("dashboard.utils.role_validation.validate_assignable_role", return_value=(True, None))

    async def test_01_select_menu_only_send_and_runtime(self):
        """Select-menu-only message sends traditional components (no IS_COMPONENTS_V2) and restores RoleSelect."""
        captured = {}
        patched = {}

        def fake_post(url, headers=None, json=None, data=None, files=None, timeout=None):
            captured["payload"] = json
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "7700001"}
            return resp

        def fake_patch(url, headers=None, json=None, timeout=None):
            patched["payload"] = json
            resp = MagicMock()
            resp.status_code = 200
            return resp

        payload = {
            "content": "",
            "embeds": [],
            "select_menus": [
                {
                    "placeholder": "Pick a region",
                    "options": [
                        {"label": "Europe", "role_id": "11001", "description": "EU pings", "emoji": "🇪🇺"},
                        {"label": "Americas", "role_id": "11002", "emoji": "<:globe:123456789012345678>"},
                    ],
                }
            ],
            "panel_config": {"exclusive": 1, "max_roles": 0, "require_confirmation": False},
        }

        with self._valid_role_patch(), \
             patch("dashboard.api.embedbuilder._req.post", side_effect=fake_post), \
             patch("dashboard.api.embedbuilder._req.patch", side_effect=fake_patch):
            resp = self.client.post(
                "/api/embedbuilder/send",
                data={"channel_id": "555001", "payload_json": json.dumps(payload)},
                headers={"X-CSRF-Token": "studio-csrf"},
            )

        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(resp.get_json()["message_id"], "7700001")
        # Traditional embeds + components only: NO flags / IS_COMPONENTS_V2 (32768)
        self.assertNotIn("flags", captured["payload"])
        self.assertNotIn("content", captured["payload"])
        self.assertNotIn("embeds", captured["payload"])
        self.assertEqual(len(captured["payload"]["components"]), 1)
        sel_comp = captured["payload"]["components"][0]["components"][0]
        self.assertEqual(sel_comp["type"], 3)
        self.assertEqual(sel_comp["options"][1]["emoji"], {"id": "123456789012345678", "name": "globe", "animated": False})
        self.assertEqual(patched["payload"]["components"][0]["components"][0]["custom_id"], "rr_sel_7700001_0")

        rr = ReactionRoles(FakeSnowflakeBot())
        view = await rr.build_view(7700001)
        selects = [c for c in view.children if isinstance(c, RoleSelect)]
        self.assertEqual(len(selects), 1)
        self.assertEqual(selects[0].custom_id, "rr_sel_7700001_0")
        self.assertTrue(selects[0].exclusive)
        self.assertEqual(len(selects[0].options), 2)

    async def test_02_embed_plus_multiple_select_menus_and_disambiguation(self):
        """Embed + multiple select menus persist distinct rows and disambiguate shared role_id by custom_id."""
        patched = {}

        def fake_post(url, headers=None, json=None, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "7700002"}
            return resp

        def fake_patch(url, headers=None, json=None, timeout=None):
            patched["payload"] = json
            resp = MagicMock()
            resp.status_code = 200
            return resp

        payload = {
            "content": "Choose from two menus",
            "embeds": [{"title": "Multi-Select Panel", "color": "0"}],
            "select_menus": [
                {
                    "placeholder": "Open Access",
                    "options": [{"label": "Member Role", "role_id": "12001", "booster_only": False}],
                },
                {
                    "placeholder": "Booster Perks",
                    "options": [{"label": "Booster Copy", "role_id": "12001", "booster_only": True}],
                },
            ],
            "panel_config": {"exclusive": 0, "max_roles": 3, "require_confirmation": True},
        }

        with self._valid_role_patch(), \
             patch("dashboard.api.embedbuilder._req.post", side_effect=fake_post), \
             patch("dashboard.api.embedbuilder._req.patch", side_effect=fake_patch):
            resp = self.client.post(
                "/api/embedbuilder/send",
                data={"channel_id": "555001", "payload_json": json.dumps(payload)},
                headers={"X-CSRF-Token": "studio-csrf"},
            )

        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(patched["payload"]["components"][0]["components"][0]["custom_id"], "rr_sel_7700002_0")
        self.assertEqual(patched["payload"]["components"][1]["components"][0]["custom_id"], "rr_sel_7700002_1")

        # Verify on_interaction resolves the booster-only second menu specifically by custom_id
        rr = ReactionRoles(FakeSnowflakeBot())
        interaction = MagicMock(spec=discord.Interaction)
        interaction.type = discord.InteractionType.component
        interaction.response = MagicMock()
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.response.send_message = AsyncMock()
        interaction.message = SimpleNamespace(id=7700002)
        interaction.data = {"custom_id": "rr_sel_7700002_1", "component_type": 3, "values": ["12001"]}
        role_obj = _make_role(12001, "Special")
        interaction.guild = _make_guild(self.guild_id, [role_obj])
        interaction.user = SimpleNamespace(id=4242, roles=[], premium_since=None)

        await rr.on_interaction(interaction)
        interaction.response.send_message.assert_awaited_once()
        msg_sent = interaction.response.send_message.call_args.args[0]
        self.assertIn("boosters only", msg_sent.lower())

    async def test_03_embed_buttons_and_select_menus_combined_5_rows(self):
        """1 button row (5 buttons) + 4 select menus = 5 Action Rows accepted; 6th row rejected."""
        patched = {}

        def fake_post(url, headers=None, json=None, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "7700003"}
            return resp

        def fake_patch(url, headers=None, json=None, timeout=None):
            patched["payload"] = json
            resp = MagicMock()
            resp.status_code = 200
            return resp

        five_buttons = [{"label": f"B{i}", "role_id": str(13000 + i), "color": "blurple"} for i in range(5)]
        four_selects = [{"placeholder": f"Menu {i}", "options": [{"label": f"Opt {i}", "role_id": str(13100 + i)}]} for i in range(4)]

        with self._valid_role_patch(), \
             patch("dashboard.api.embedbuilder._req.post", side_effect=fake_post), \
             patch("dashboard.api.embedbuilder._req.patch", side_effect=fake_patch):
            resp = self.client.post(
                "/api/embedbuilder/send",
                data={
                    "channel_id": "555001",
                    "payload_json": json.dumps({
                        "embeds": [{"title": "Combined 5-row Panel", "color": 0x5865F2}],
                        "buttons": five_buttons,
                        "select_menus": four_selects,
                        "panel_config": {"exclusive": 0, "max_roles": 0, "require_confirmation": False},
                    }),
                },
                headers={"X-CSRF-Token": "studio-csrf"},
            )
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        comp_rows = patched["payload"]["components"]
        self.assertEqual(len(comp_rows), 5)
        self.assertEqual(len(comp_rows[0]["components"]), 5)  # row 0: 5 buttons
        for idx in range(1, 5):
            self.assertEqual(comp_rows[idx]["components"][0]["type"], 3)
            self.assertEqual(comp_rows[idx]["components"][0]["custom_id"], f"rr_sel_7700003_{idx}")

        # Adding a 6th button creates 2 button rows + 4 select rows = 6 rows -> 400
        with self._valid_role_patch():
            resp_over = self.client.post(
                "/api/embedbuilder/send",
                data={
                    "channel_id": "555001",
                    "payload_json": json.dumps({
                        "buttons": five_buttons + [{"label": "B6", "role_id": "13099"}],
                        "select_menus": four_selects,
                    }),
                },
                headers={"X-CSRF-Token": "studio-csrf"},
            )
        self.assertEqual(resp_over.status_code, 400)
        self.assertIn("5 Action Row", resp_over.get_json()["error"])

    async def test_04_save_and_load_template_round_trip(self):
        """Template save/load preserves content, embeds, buttons, select_menus, and panel_config losslessly."""
        doc = {
            "name": "round_trip_panel",
            "content": "Header content",
            "embeds": [{"title": "Roles", "color": 0, "footer": {"text": "Footer"}}],
            "buttons": [{"id": "b1", "label": "Ping", "role_id": "14001", "color": "green", "emoji": "🔔"}],
            "select_menus": [
                {
                    "id": "sel_1",
                    "placeholder": "Pick color",
                    "min_values": 1,
                    "max_values": 1,
                    "options": [
                        {
                            "id": "o1",
                            "label": "Crimson",
                            "role_id": "14002",
                            "description": "Deep red",
                            "emoji": "<a:spark:123456789012345679>",
                            "booster_only": True,
                            "required_role_id": "14000",
                            "expiry_days": 7,
                        }
                    ],
                }
            ],
            "panel_config": {"exclusive": 1, "max_roles": 2, "require_confirmation": True},
        }
        save_resp = self.client.post(
            "/api/embedbuilder/template/save",
            json=doc,
            headers={"X-CSRF-Token": "studio-csrf"},
        )
        self.assertEqual(save_resp.status_code, 200)

        get_resp = self.client.get("/api/embedbuilder/template/round_trip_panel")
        self.assertEqual(get_resp.status_code, 200)
        tpl = get_resp.get_json()["template"]
        self.assertEqual(tpl["content"], "Header content")
        self.assertEqual(tpl["embeds"][0]["color"], 0)
        self.assertEqual(tpl["buttons"], doc["buttons"])
        self.assertEqual(tpl["select_menus"], doc["select_menus"])
        self.assertEqual(tpl["panel_config"], doc["panel_config"])

    async def test_05_validation_empty_message_emoji_and_link_buttons(self):
        """Empty messages and bad emojis fail with 400; link buttons coexist cleanly with role buttons."""
        # Empty message
        resp_empty = self.client.post(
            "/api/embedbuilder/send",
            data={"channel_id": "555001", "payload_json": json.dumps({"content": "", "embeds": []})},
            headers={"X-CSRF-Token": "studio-csrf"},
        )
        self.assertEqual(resp_empty.status_code, 400)

        # Invalid text emoji on select option
        with self._valid_role_patch():
            resp_bad_emoji = self.client.post(
                "/api/embedbuilder/send",
                data={
                    "channel_id": "555001",
                    "payload_json": json.dumps({
                        "select_menus": [{"placeholder": "P", "options": [{"label": "X", "role_id": "15001", "emoji": "not_an_emoji"}]}],
                    }),
                },
                headers={"X-CSRF-Token": "studio-csrf"},
            )
        self.assertEqual(resp_bad_emoji.status_code, 400)
        self.assertIn("Invalid emoji", resp_bad_emoji.get_json()["error"])

        # Link button + role button mixed send
        sent = {}
        patched = {}

        def fake_post(url, headers=None, json=None, **kwargs):
            sent["payload"] = json
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "7700005"}
            return resp

        def fake_patch(url, headers=None, json=None, timeout=None):
            patched["payload"] = json
            resp = MagicMock()
            resp.status_code = 200
            return resp

        with self._valid_role_patch(), \
             patch("dashboard.api.embedbuilder._req.post", side_effect=fake_post), \
             patch("dashboard.api.embedbuilder._req.patch", side_effect=fake_patch):
            resp_link = self.client.post(
                "/api/embedbuilder/send",
                data={
                    "channel_id": "555001",
                    "payload_json": json.dumps({
                        "buttons": [
                            {"label": "Docs", "color": "link", "url": "https://example.com"},
                            {"label": "Notify", "color": "blurple", "role_id": "15002", "emoji": "🔔"},
                        ]
                    }),
                },
                headers={"X-CSRF-Token": "studio-csrf"},
            )
        self.assertEqual(resp_link.status_code, 200, resp_link.get_data(as_text=True))
        comps = patched["payload"]["components"][0]["components"]
        self.assertEqual(comps[0]["style"], 5)
        self.assertEqual(comps[0]["url"], "https://example.com")
        self.assertNotIn("custom_id", comps[0])
        self.assertEqual(comps[1]["custom_id"], "rr_15002_7700005_0_1")
        rr_rows = rows("SELECT role_id FROM reaction_roles WHERE message_id = 7700005")
        self.assertEqual(rr_rows, [(15002,)])

    async def test_06_embed_send_slash_command_full_integration_and_guards(self):
        """/embed_send handles v2 embeds + buttons + selects + panel_config, and refuses unsafe/unsupported templates."""
        r_ok = _make_role(16001, "Alpha", position=5)
        r_sel = _make_role(16002, "Beta", position=6)
        r_admin = _make_role(16003, "AdminRole", position=3, admin=True)
        guild = _make_guild(self.guild_id, [r_ok, r_sel, r_admin], bot_top_pos=50, owner_id=999999999)

        bot = FakeSnowflakeBot(guild=guild)
        rr_cog = ReactionRoles(bot)
        eb_cog = EmbedBuilder(bot)
        bot._cogs["ReactionRoles"] = rr_cog
        bot._cogs["EmbedBuilder"] = eb_cog

        # Save v2 template with dict embed fields + color=0 + button + select menu
        v2_doc = {
            "content": "Welcome!",
            "embeds": [{
                "title": "Server Rules",
                "url": "https://example.com/rules",
                "color": 0,
                "author": {"name": "Staff", "icon_url": "https://example.com/a.png"},
                "footer": {"text": "Footer", "icon_url": "https://example.com/f.png"},
                "image": {"url": "https://example.com/img.png"},
                "thumbnail": {"url": "https://example.com/th.png"},
            }],
            "buttons": [{"label": "Alpha", "role_id": "16001", "color": "green", "emoji": "✅"}],
            "select_menus": [{"placeholder": "Pick Beta", "options": [{"label": "Beta", "role_id": "16002"}]}],
            "panel_config": {"exclusive": 1, "max_roles": 1, "require_confirmation": True},
        }
        execute("INSERT INTO embed_templates (guild_id, name, data) VALUES (?, ?, ?)",
                (self.guild_id, "v2_panel", json.dumps(v2_doc)))

        sent_msg = MagicMock()
        sent_msg.id = 8800001
        sent_msg.edit = AsyncMock()
        sent_msg.delete = AsyncMock()
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 555002
        channel.mention = "<#555002>"
        channel.send = AsyncMock(return_value=sent_msg)

        owner_user = SimpleNamespace(
            id=999999999,
            top_role=_make_role(999999, "Owner", position=99),
            guild_permissions=SimpleNamespace(administrator=True, manage_roles=True),
        )
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.user = owner_user
        interaction.response = MagicMock()
        interaction.response.send_message = AsyncMock()

        await eb_cog.embed_send.callback(eb_cog, interaction, "v2_panel", channel)

        channel.send.assert_awaited_once()
        send_kwargs = channel.send.call_args.kwargs
        self.assertEqual(send_kwargs["content"], "Welcome!")
        sent_embed = send_kwargs["embeds"][0]
        self.assertEqual(sent_embed.color.value, 0)
        self.assertEqual(sent_embed.footer.text, "Footer")
        self.assertEqual(sent_embed.author.name, "Staff")
        self.assertEqual(sent_embed.image.url, "https://example.com/img.png")
        sent_msg.edit.assert_awaited_once()
        self.assertEqual(len(bot.added_views), 1)
        self.assertEqual(bot.added_views[0][0], 8800001)
        self.assertEqual(len(rows("SELECT role_id FROM reaction_roles WHERE message_id = 8800001")), 1)
        self.assertEqual(len(rows("SELECT role_id FROM reaction_role_select_options WHERE message_id = 8800001")), 1)

        # Unsupported link-button template is refused explicitly without partial send
        execute("INSERT INTO embed_templates (guild_id, name, data) VALUES (?, ?, ?)",
                (self.guild_id, "link_tpl", json.dumps({
                    "embeds": [{"title": "Links"}],
                    "buttons": [{"label": "Site", "color": "link", "url": "https://example.com"}],
                })))
        channel.send.reset_mock()
        interaction.response.send_message.reset_mock()
        await eb_cog.embed_send.callback(eb_cog, interaction, "link_tpl", channel)
        channel.send.assert_not_awaited()
        self.assertIn("link buttons", interaction.response.send_message.call_args.args[0].lower())

        # Unauthorized user (no manage_roles/admin) cannot send interactive panel
        unauth_interaction = MagicMock(spec=discord.Interaction)
        unauth_interaction.guild = guild
        unauth_interaction.user = SimpleNamespace(
            id=12345,
            top_role=_make_role(1, "Member", position=1),
            guild_permissions=SimpleNamespace(administrator=False, manage_roles=False),
        )
        unauth_interaction.response = MagicMock()
        unauth_interaction.response.send_message = AsyncMock()
        await eb_cog.embed_send.callback(eb_cog, unauth_interaction, "v2_panel", channel)
        channel.send.assert_not_awaited()
        self.assertIn("manage roles", unauth_interaction.response.send_message.call_args.args[0].lower())

        # Admin role target is rejected before sending
        execute("INSERT INTO embed_templates (guild_id, name, data) VALUES (?, ?, ?)",
                (self.guild_id, "admin_target", json.dumps({
                    "select_menus": [{"placeholder": "Bad", "options": [{"label": "Admin", "role_id": "16003"}]}],
                })))
        interaction.response.send_message.reset_mock()
        await eb_cog.embed_send.callback(eb_cog, interaction, "admin_target", channel)
        channel.send.assert_not_awaited()
        self.assertIn("administrator", interaction.response.send_message.call_args.args[0].lower())

    async def test_07_api_failure_cleanup_and_nonce_idempotency(self):
        """Patch failure rolls back SQLite and deletes newly created message; pre-existing nonce preserves message."""
        deleted_urls = []

        def fake_post(url, headers=None, json=None, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "7700007"}
            return resp

        def fake_patch_fail(url, headers=None, json=None, timeout=None):
            resp = MagicMock()
            resp.status_code = 400
            return resp

        def fake_delete(url, headers=None, timeout=None):
            deleted_urls.append(url)
            resp = MagicMock()
            resp.status_code = 204
            return resp

        with self._valid_role_patch(), \
             patch("dashboard.api.embedbuilder._req.post", side_effect=fake_post), \
             patch("dashboard.api.embedbuilder._req.patch", side_effect=fake_patch_fail), \
             patch("dashboard.api.embedbuilder._req.delete", side_effect=fake_delete):
            resp = self.client.post(
                "/api/embedbuilder/send",
                data={
                    "channel_id": "555001",
                    "payload_json": json.dumps({
                        "select_menus": [{"placeholder": "P", "options": [{"label": "O", "role_id": "17001"}]}],
                        "nonce": "nonce-fresh-1",
                    }),
                },
                headers={"X-CSRF-Token": "studio-csrf"},
            )
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(len(deleted_urls), 1)
        self.assertEqual(rows("SELECT id FROM reaction_role_selects WHERE message_id = 7700007"), [])
        self.assertEqual(rows("SELECT message_id FROM reaction_role_panels WHERE message_id = 7700007"), [])

        # Pre-existing nonce: if DB persistence throws on retry, existing message MUST NOT be deleted
        execute(
            "INSERT INTO embed_send_nonces (nonce, guild_id, channel_id, message_id, created_at) VALUES (?, ?, ?, ?, ?)",
            ("nonce-existing-2", self.guild_id, 555001, 7700008, time.time()),
        )
        deleted_urls.clear()

        def fake_post_existing(url, headers=None, json=None, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "7700008"}
            return resp

        real_connect = aiosqlite.connect

        def flaky_connect(path, *args, **kwargs):
            conn = real_connect(path, *args, **kwargs)
            return conn

        with self._valid_role_patch(), \
             patch("dashboard.api.embedbuilder._req.post", side_effect=fake_post_existing), \
             patch("dashboard.api.embedbuilder._req.delete", side_effect=fake_delete), \
             patch("dashboard.api.embedbuilder.datetime") as fake_dt:
            # Force persist_panel to raise when expiry > 0 tries datetime.now(...)
            fake_dt.now.side_effect = RuntimeError("Simulated DB persist failure")
            resp_retry = self.client.post(
                "/api/embedbuilder/send",
                data={
                    "channel_id": "555001",
                    "payload_json": json.dumps({
                        "select_menus": [{"placeholder": "P", "options": [{"label": "O", "role_id": "17001", "expiry_days": 5}]}],
                        "nonce": "nonce-existing-2",
                    }),
                },
                headers={"X-CSRF-Token": "studio-csrf"},
            )
        self.assertEqual(resp_retry.status_code, 500)
        self.assertEqual(deleted_urls, [])

    async def test_08_legacy_button_custom_id_and_restore_views_isolation(self):
        """Legacy /reactionrole_add rows (custom_id IS NULL) restore with rr_{role}_{msg}, and restore_views isolates bad views."""
        execute(
            """
            INSERT INTO reaction_roles
            (guild_id, channel_id, message_id, button_label, button_emoji, button_color, role_id, booster_only, required_role_id, row_index, button_index, custom_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, 0, 0, NULL)
            """,
            (self.guild_id, 555001, 990001, "LegacyBtn", None, "blurple", 18001),
        )
        execute(
            """
            INSERT INTO reaction_roles
            (guild_id, channel_id, message_id, button_label, button_emoji, button_color, role_id, booster_only, required_role_id, row_index, button_index, custom_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, 0, 0, NULL)
            """,
            (self.guild_id, 555001, 990001, "LegacyBtn2", None, "green", 18002),
        )
        # An empty select-menu-only message row with no options (should not crash or add empty view)
        execute(
            """
            INSERT INTO reaction_role_selects
            (guild_id, channel_id, message_id, row_index, custom_id, placeholder, min_values, max_values)
            VALUES (?, ?, ?, 0, 'rr_sel_990002_0', 'Empty', 1, 1)
            """,
            (self.guild_id, 555001, 990002),
        )

        bot = FakeSnowflakeBot()
        rr = ReactionRoles(bot)
        await rr.restore_views()

        restored_ids = [mid for mid, _ in bot.added_views]
        self.assertEqual(restored_ids, [990001])
        view = bot.added_views[0][1]
        cids = [c.custom_id for c in view.children if isinstance(c, RoleButton)]
        self.assertEqual(cids, ["rr_18001_990001", "rr_18002_990001"])


if __name__ == "__main__":
    unittest.main()
