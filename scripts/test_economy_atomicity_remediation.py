"""Wallet/ledger atomicity and balanced transfer-reversal regressions.

Run: python scripts/test_economy_atomicity_remediation.py
Uses only a temporary SQLite database and mocked ledger failures.
"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TMP = tempfile.TemporaryDirectory(prefix="nilive-economy-remediation-")
os.environ["DATABASE_PATH"] = os.path.join(_TMP.name, "economy.db")
os.environ["OWNER_ID"] = "999"

import aiosqlite
import database
import utils.economy_safe as economy_safe
import utils.ledger as ledger

GUILD, USER, OTHER = 10, 100, 200


class EconomyAtomicityTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(database.init_db())

    async def asyncSetUp(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("DELETE FROM transaction_ledger")
            await db.execute("DELETE FROM economy")
            await db.commit()

    async def wallet(self, user_id, balance=0, diamonds=0):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute(
                "INSERT INTO economy(guild_id,user_id,balance,diamonds) VALUES (?,?,?,?)",
                (GUILD, user_id, balance, diamonds))
            await db.commit()

    async def economy(self, user_id):
        async with aiosqlite.connect(database.DB_PATH) as db:
            return await (await db.execute(
                "SELECT balance,diamonds FROM economy WHERE guild_id=? AND user_id=?",
                (GUILD, user_id))).fetchone()

    async def ledger_rows(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            return await (await db.execute(
                "SELECT id,user_id,currency,amount,type,reversed FROM transaction_ledger ORDER BY id"
            )).fetchall()

    async def test_standalone_wallet_operations_roll_back_when_ledger_write_fails(self):
        cases = [
            ("transfer", lambda: economy_safe.safe_transfer(GUILD, USER, OTHER, 40)),
            ("convert", lambda: economy_safe.safe_convert(GUILD, USER, 50, 5)),
            ("deduct", lambda: economy_safe.safe_deduct(GUILD, USER, 40)),
            ("credit", lambda: economy_safe.safe_credit(GUILD, USER, 40)),
            ("admin", lambda: economy_safe.safe_admin_deduct(GUILD, USER, 40)),
        ]
        for name, operation in cases:
            with self.subTest(operation=name):
                async with aiosqlite.connect(database.DB_PATH) as db:
                    await db.execute("DELETE FROM transaction_ledger")
                    await db.execute("DELETE FROM economy")
                    await db.execute("INSERT INTO economy(guild_id,user_id,balance,diamonds) VALUES (?,?,100,10)",
                                     (GUILD, USER))
                    await db.commit()
                with patch("utils.ledger.log_transaction", new=AsyncMock(side_effect=RuntimeError("forced ledger failure"))):
                    with self.assertRaisesRegex(RuntimeError, "forced ledger failure"):
                        await operation()
                self.assertEqual(await self.economy(USER), (100, 10), name)
                self.assertEqual(await self.ledger_rows(), [], name)

    async def test_successful_transfer_commits_both_wallets_and_both_ledger_legs(self):
        await self.wallet(USER, 100)
        await economy_safe.safe_transfer(GUILD, USER, OTHER, 40, source="test")
        self.assertEqual(await self.economy(USER), (60, 0))
        self.assertEqual(await self.economy(OTHER), (40, 0))
        rows = await self.ledger_rows()
        self.assertEqual([(r[1], r[3], r[4]) for r in rows], [
            (USER, -40, "transfer_out"), (OTHER, 40, "transfer_in")])

    async def test_caller_owned_transaction_is_not_committed_or_rolled_back_by_helper(self):
        await self.wallet(USER, 100)
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            with patch("utils.ledger.log_transaction", new=AsyncMock(side_effect=RuntimeError("forced"))):
                with self.assertRaisesRegex(RuntimeError, "forced"):
                    await economy_safe.safe_deduct(GUILD, USER, 40, db=db)
            # Still inside the caller's transaction after the helper propagates.
            await db.execute("ROLLBACK")
        self.assertEqual(await self.economy(USER), (100, 0))
        self.assertEqual(await self.ledger_rows(), [])

    async def test_transfer_reversal_is_balanced_pair_idempotent_and_retry_safe(self):
        await self.wallet(USER, 100)
        await economy_safe.safe_transfer(GUILD, USER, OTHER, 40, source="test")
        rows = await self.ledger_rows()
        transfer_out = next(r[0] for r in rows if r[4] == "transfer_out")
        transfer_in = next(r[0] for r in rows if r[4] == "transfer_in")

        first = await ledger.reverse_transaction(transfer_out, GUILD, reversed_by=999)
        self.assertTrue(first["success"], first)
        self.assertEqual(first["new_balance"], 100)
        self.assertEqual(await self.economy(USER), (100, 0))
        self.assertEqual(await self.economy(OTHER), (0, 0))

        second = await ledger.reverse_transaction(transfer_out, GUILD, reversed_by=999)
        self.assertEqual(second, {"success": False, "error": "Already reversed"})
        other_leg = await ledger.reverse_transaction(transfer_in, GUILD, reversed_by=999)
        self.assertEqual(other_leg, {"success": False, "error": "Already reversed"})
        self.assertEqual(await self.economy(USER), (100, 0))
        self.assertEqual(await self.economy(OTHER), (0, 0))
        marked = await self.ledger_rows()
        self.assertEqual(len(marked), 4)  # two originals + two compensations
        self.assertEqual(sum(r[5] for r in marked), 2)  # only the original legs are marked
        self.assertEqual(sum(r[3] for r in marked), 0)

    async def test_compensation_rows_are_terminal_and_cannot_mint_or_destroy_value(self):
        await self.wallet(USER, 100)
        await economy_safe.safe_transfer(GUILD, USER, OTHER, 40, source="test")
        transfer_out = next(r[0] for r in await self.ledger_rows() if r[4] == "transfer_out")
        self.assertTrue((await ledger.reverse_transaction(
            transfer_out, GUILD, reversed_by=999))["success"])
        compensation = next(r for r in await self.ledger_rows() if r[4] == "reversal")
        before = await self.economy(USER), await self.economy(OTHER)
        result = await ledger.reverse_transaction(compensation[0], GUILD, reversed_by=999)
        self.assertFalse(result["success"])
        self.assertIn("cannot be reversed", result["error"])
        self.assertEqual((await self.economy(USER), await self.economy(OTHER)), before)

    async def test_transfer_reversal_fails_closed_if_recipient_spent_the_funds(self):
        await self.wallet(USER, 100)
        await economy_safe.safe_transfer(GUILD, USER, OTHER, 40, source="test")
        await economy_safe.safe_deduct(GUILD, OTHER, 40, source="test")
        transfer_out = next(r[0] for r in await self.ledger_rows() if r[4] == "transfer_out")
        result = await ledger.reverse_transaction(transfer_out, GUILD, reversed_by=999)
        self.assertFalse(result["success"])
        self.assertIn("enough balance", result["error"])
        self.assertEqual(await self.economy(USER), (60, 0))
        self.assertEqual(await self.economy(OTHER), (0, 0))
        rows = await self.ledger_rows()
        self.assertFalse(any(r[4] == "reversal" for r in rows))
        self.assertEqual(sum(r[5] for r in rows), 0)
    async def test_conversion_reversal_restores_both_currencies_and_claims_both_legs(self):
        await self.wallet(USER, 500, 0)
        await economy_safe.safe_convert(GUILD, USER, 500, 100, source="test")
        self.assertEqual(await self.economy(USER), (0, 5))
        rows = await self.ledger_rows()
        convert_out = next(r[0] for r in rows if r[4] == "convert_out")
        result = await ledger.reverse_transaction(convert_out, GUILD, reversed_by=999)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["new_balance"], 500)
        self.assertEqual(await self.economy(USER), (500, 0))
        marked = await self.ledger_rows()
        self.assertEqual(len(marked), 4)
        self.assertEqual(sum(r[5] for r in marked), 2)
        self.assertEqual(sum(r[3] for r in marked), 0)
        other_leg = next(r[0] for r in rows if r[4] == "convert_in")
        self.assertFalse((await ledger.reverse_transaction(
            other_leg, GUILD, reversed_by=999))["success"])

    async def test_ambiguous_conversion_counterpart_is_not_reversed(self):
        await self.wallet(USER, 1000, 0)
        await economy_safe.safe_convert(GUILD, USER, 100, 100, source="test")
        await economy_safe.safe_convert(GUILD, USER, 200, 100, source="test")
        rows = await self.ledger_rows()
        convert_out = next(r[0] for r in rows if r[4] == "convert_out")
        result = await ledger.reverse_transaction(convert_out, GUILD, reversed_by=999)
        self.assertFalse(result["success"])
        self.assertIn("ambiguous", result["error"])
        self.assertEqual(await self.economy(USER), (700, 3))
        self.assertFalse(any(r[5] for r in await self.ledger_rows()))

    async def test_conversion_reversal_fails_closed_when_diamonds_were_spent(self):
        await self.wallet(USER, 500, 0)
        await economy_safe.safe_convert(GUILD, USER, 500, 100, source="test")
        await economy_safe.safe_deduct(GUILD, USER, 5, currency="diamonds", source="test")
        convert_out = next(r[0] for r in await self.ledger_rows() if r[4] == "convert_out")
        result = await ledger.reverse_transaction(convert_out, GUILD, reversed_by=999)
        self.assertFalse(result["success"])
        self.assertIn("enough balance", result["error"])
        self.assertEqual(await self.economy(USER), (0, 0))
        marked = await self.ledger_rows()
        self.assertFalse(any(r[4] == "reversal" for r in marked))
        self.assertFalse(any(r[5] for r in marked))


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        _TMP.cleanup()
