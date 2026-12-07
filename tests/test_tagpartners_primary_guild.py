"""Regression coverage for discord.py's PrimaryGuild model in TagPartners.

The Discord model is real; only the database and reward boundary are stubbed.
No database file, Discord request, or production setting is touched.
Run: python -m unittest tests.test_tagpartners_primary_guild
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord


REPO_ROOT = Path(__file__).resolve().parents[1]
TAGPARTNERS_PATH = REPO_ROOT / "cogs" / "tagpartners.py"


class _Cursor:
    def __init__(self, row):
        self.row = row

    async def fetchone(self):
        return self.row


class _Connection:
    def __init__(self, calls):
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, query, params=()):
        self.calls.append((" ".join(query.split()), params))
        if "SELECT reward_type" in query:
            return _Cursor(("xp", 15, None, "Partner welcome"))
        if "SELECT 1 FROM tag_join_reward_log" in query:
            return _Cursor(None)
        return _Cursor(None)

    async def commit(self):
        return None


class TagPartnersPrimaryGuildTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db_calls = []
        database_stub = ModuleType("database")
        database_stub.DB_PATH = ":tagpartners-primary-guild-test:"

        reward_stub = ModuleType("utils.reward_engine")
        class RewardError(Exception):
            pass
        reward_stub.RewardError = RewardError
        reward_stub.give_reward = AsyncMock(return_value={
            "success": True,
            "pending": False,
            "warning": None,
        })

        self._module_name = "_tagpartners_primary_guild_test_module"
        spec = importlib.util.spec_from_file_location(self._module_name, TAGPARTNERS_PATH)
        self.assertIsNotNone(spec)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {
            "database": database_stub,
            "utils.reward_engine": reward_stub,
        }):
            sys.modules[self._module_name] = module
            spec.loader.exec_module(module)
        self.addCleanup(sys.modules.pop, self._module_name, None)

        self.cog_module = module
        self.cog = module.TagPartners.__new__(module.TagPartners)
        self.cog.bot = object()
        self.cog_module.give_reward.reset_mock()

    def primary_guild(self, *, enabled, wire_guild_id=142000000000000001):
        data = {"identity_enabled": enabled}
        if wire_guild_id is not ...:
            data["identity_guild_id"] = str(wire_guild_id)
        return discord.PrimaryGuild(state=object(), data=data)

    def member(self, primary):
        member = SimpleNamespace(
            bot=False,
            id=142000000000000099,
            guild=SimpleNamespace(id=142000000000000002),
            primary_guild=primary,
        )
        member.send = AsyncMock()
        return member

    async def run_join_with_db(self, member):
        with patch.object(
            self.cog_module.aiosqlite,
            "connect",
            side_effect=lambda _path: _Connection(self.db_calls),
        ):
            await self.cog_module.TagPartners.on_member_join(self.cog, member)

    async def assert_join_skips_cleanly(self, primary):
        member = self.member(primary)
        with patch.object(
            self.cog_module.aiosqlite,
            "connect",
            side_effect=AssertionError("ineligible tag must not query reward storage"),
        ):
            await self.cog_module.TagPartners.on_member_join(self.cog, member)
        self.cog_module.give_reward.assert_not_awaited()

    async def test_enabled_primary_guild_uses_model_id(self):
        primary = self.primary_guild(enabled=True)
        self.assertEqual(primary.id, 142000000000000001)
        self.assertFalse(hasattr(primary, "identity_guild_id"))
        member = self.member(primary)

        await self.run_join_with_db(member)

        self.assertTrue(any(
            "partner_guild_id = ?" in query and params[1] == primary.id
            for query, params in self.db_calls
        ))
        self.cog_module.give_reward.assert_awaited_once()
        self.assertEqual(self.cog_module.give_reward.await_args.args[1:3],
                         (member.guild.id, member.id))
        member.send.assert_awaited_once_with("Partner welcome")

    async def test_identity_disabled_is_ignored(self):
        await self.assert_join_skips_cleanly(
            self.primary_guild(enabled=False, wire_guild_id=142000000000000001))

    async def test_enabled_identity_without_guild_id_is_ignored(self):
        primary = self.primary_guild(enabled=True, wire_guild_id=...)
        self.assertIsNone(primary.id)
        await self.assert_join_skips_cleanly(primary)

    async def test_legacy_member_without_primary_guild_payload_is_ignored(self):
        # discord.py's normal legacy/default model has identity disabled and
        # no guild id; it must not be treated as a configured partner tag.
        primary = discord.PrimaryGuild._default(state=object())
        self.assertFalse(primary.identity_enabled)
        self.assertIsNone(primary.id)
        await self.assert_join_skips_cleanly(primary)

    async def test_member_join_completes_with_real_primary_guild_model(self):
        # Exercises the reported on_member_join path end-to-end through its DB
        # reads, reward call, idempotency log write, and welcome message.
        member = self.member(self.primary_guild(enabled=True))
        await self.run_join_with_db(member)
        self.assertEqual(
            [query for query, _ in self.db_calls].count(
                "INSERT OR IGNORE INTO tag_join_reward_log (guild_id, partner_guild_id, user_id) VALUES (?, ?, ?)"
            ),
            1,
        )
        self.cog_module.give_reward.assert_awaited_once()
        member.send.assert_awaited_once_with("Partner welcome")


if __name__ == "__main__":
    unittest.main()
