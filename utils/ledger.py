import aiosqlite
import json
from database import DB_PATH

VALID_CURRENCIES = {"balance", "diamonds", "xp"}
# Phase 5 / Economy v2: added convert_in/convert_out for the coins→diamonds
# exchange (see utils/economy_safe.safe_convert). Same idea as
# transfer_in/transfer_out but between two different currency columns on
# the same user, not between two users.
VALID_TYPES = {"credit", "deduct", "transfer_in", "transfer_out",
               "convert_in", "convert_out", "reversal"}


class LedgerError(Exception):
    pass


async def log_transaction(guild_id: int, user_id: int, currency: str,
                           amount: int, balance_after: int | None,
                           type: str, reason: str = None,
                           source: str = "system",
                           related_user_id: int = None, *,
                           db: aiosqlite.Connection | None = None) -> int:
    """Write a ledger row; an optional caller-owned transaction is not committed.

    Existing callers retain the standalone connection/commit behavior.
    """
    if currency not in VALID_CURRENCIES:
        raise LedgerError(f"Unknown currency: {currency!r}")
    if type not in VALID_TYPES:
        raise LedgerError(f"Unknown transaction type: {type!r}")

    async def insert(connection):
        cursor = await connection.execute("""
            INSERT INTO transaction_ledger
                (guild_id, user_id, currency, amount, balance_after,
                 type, reason, source, related_user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (guild_id, user_id, currency, int(amount),
              balance_after, type, reason, source, related_user_id))
        return cursor.lastrowid

    if db is not None:
        return await insert(db)
    async with aiosqlite.connect(DB_PATH) as connection:
        row_id = await insert(connection)
        await connection.commit()
        return row_id


async def get_user_ledger(guild_id: int, user_id: int,
                           limit: int = 50, currency: str = None) -> list[dict]:
    query = """
        SELECT id, user_id, currency, amount, balance_after, type, reason,
               source, related_user_id, reversed, reversed_at, created_at
        FROM transaction_ledger
        WHERE guild_id = ? AND user_id = ?
    """
    params: list = [guild_id, user_id]
    if currency:
        query += " AND currency = ?"
        params.append(currency)
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()

    return [{
        "id": r[0], "user_id": r[1], "currency": r[2], "amount": r[3],
        "balance_after": r[4], "type": r[5], "reason": r[6],
        "source": r[7], "related_user_id": r[8],
        "reversed": bool(r[9]), "reversed_at": r[10], "created_at": r[11],
    } for r in rows]


async def count_user_ledger(guild_id: int, user_id: int,
                             currency: str = None) -> int:
    """
    Total ledger rows for one member, for Wallet → Receipts pagination
    (knowing the page count up front is what lets the Forward button be
    disabled on the last page instead of paging into an empty list).
    """
    query = ("SELECT COUNT(*) FROM transaction_ledger "
             "WHERE guild_id = ? AND user_id = ?")
    params: list = [guild_id, user_id]
    if currency:
        query += " AND currency = ?"
        params.append(currency)

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(query, params)
        row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def get_user_ledger_page(guild_id: int, user_id: int,
                                currency: str = None,
                                offset: int = 0,
                                limit: int = 8) -> list[dict]:
    """
    One page of a member's transactions, newest first.

    Separate from get_user_ledger() rather than bolting an offset onto
    it: that function is already used by the dashboard with its own
    limit semantics, and adding a parameter with a default is exactly
    how a shared helper quietly changes behaviour for an existing
    caller. Ordering adds `id DESC` as a tiebreaker because created_at
    is a second-resolution CURRENT_TIMESTAMP — several rows from one
    action (a convert writes convert_out + convert_in) share the same
    timestamp, and without the tiebreaker SQLite's row order between
    them is unspecified, which can duplicate or skip a row across a
    page boundary.
    """
    query = """
        SELECT id, user_id, currency, amount, balance_after, type, reason,
               source, related_user_id, reversed, reversed_at, created_at
        FROM transaction_ledger
        WHERE guild_id = ? AND user_id = ?
    """
    params: list = [guild_id, user_id]
    if currency:
        query += " AND currency = ?"
        params.append(currency)
    query += " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
    params.extend([max(1, int(limit)), max(0, int(offset))])

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()

    return [{
        "id": r[0], "user_id": r[1], "currency": r[2], "amount": r[3],
        "balance_after": r[4], "type": r[5], "reason": r[6],
        "source": r[7], "related_user_id": r[8],
        "reversed": bool(r[9]), "reversed_at": r[10], "created_at": r[11],
    } for r in rows]


async def get_guild_ledger(guild_id: int, limit: int = 100,
                            currency: str = None,
                            source: str = None) -> list[dict]:
    query = """
        SELECT id, user_id, currency, amount, balance_after, type,
               reason, source, related_user_id, reversed,
               reversed_at, created_at
        FROM transaction_ledger
        WHERE guild_id = ?
    """
    params: list = [guild_id]
    if currency:
        query += " AND currency = ?"
        params.append(currency)
    if source:
        query += " AND source = ?"
        params.append(source)
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()

    return [{
        "id": r[0], "user_id": r[1], "currency": r[2], "amount": r[3],
        "balance_after": r[4], "type": r[5], "reason": r[6],
        "source": r[7], "related_user_id": r[8],
        "reversed": bool(r[9]), "reversed_at": r[10], "created_at": r[11],
    } for r in rows]


async def reverse_transaction(ledger_id: int, guild_id: int,
                               reversed_by: int = None,
                               reason: str = "Reversed via dashboard") -> dict:
    """Atomically undo one movement, or both legs of a transfer.

    Reversal markers, wallet changes and compensating ledger rows share one
    BEGIN IMMEDIATE transaction. A retry or concurrent second process therefore
    cannot move value twice. Transfer legs written by safe_transfer share their
    timestamp/source/reason and reciprocal user IDs; both are claimed together
    so reversing either leg cannot later reverse the other and create value.
    Legacy transfer rows without an identifiable counterpart fail closed.
    """
    async with aiosqlite.connect(DB_PATH, timeout=10) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute("""
                SELECT id, user_id, currency, amount, type, reason, source,
                       related_user_id, created_at, reversed
                FROM transaction_ledger
                WHERE id = ? AND guild_id = ?
            """, (ledger_id, guild_id))
            row = await cursor.fetchone()
            if not row:
                await db.execute("ROLLBACK")
                return {"success": False, "error": "Ledger entry not found"}
            (_id, user_id, currency, amount, movement_type, original_reason,
             source, related_user_id, created_at, reversed) = row
            amount = int(amount or 0)
            if reversed:
                await db.execute("ROLLBACK")
                return {"success": False, "error": "Already reversed"}
            if movement_type == "reversal":
                # Compensation rows are terminal. Reversing one would re-open
                # an already settled operation and could mint or destroy value.
                await db.execute("ROLLBACK")
                return {"success": False, "error": "Reversal entries cannot be reversed"}
            if currency not in ("balance", "diamonds"):
                await db.execute("ROLLBACK")
                return {"success": False,
                        "error": f"Reversal not supported for currency '{currency}'"}

            movements = [(user_id, currency, -amount)]
            claim_ids = [_id]
            if movement_type in ("transfer_in", "transfer_out"):
                if not related_user_id:
                    await db.execute("ROLLBACK")
                    return {"success": False,
                            "error": "Transfer counterpart is missing; reversal refused"}
                opposite_type = ("transfer_in" if movement_type == "transfer_out"
                                 else "transfer_out")
                cursor = await db.execute("""
                    SELECT id, user_id, amount
                    FROM transaction_ledger
                    WHERE guild_id = ? AND user_id = ? AND related_user_id = ?
                      AND currency = ? AND amount = ? AND type = ?
                      AND reason IS ? AND source IS ? AND created_at = ?
                      AND reversed = 0
                    ORDER BY id LIMIT 1
                """, (guild_id, related_user_id, user_id, currency, -amount,
                      opposite_type, original_reason, source, created_at))
                counterpart = await cursor.fetchone()
                if not counterpart:
                    await db.execute("ROLLBACK")
                    return {"success": False,
                            "error": "Transfer counterpart not found; reversal refused"}
                claim_ids.append(counterpart[0])
                movements.append((counterpart[1], currency, -int(counterpart[2] or 0)))
            elif movement_type in ("convert_in", "convert_out"):
                expected_currency = ("balance" if movement_type == "convert_out"
                                     else "diamonds")
                expected_sign = -1 if movement_type == "convert_out" else 1
                if currency != expected_currency or amount * expected_sign <= 0:
                    await db.execute("ROLLBACK")
                    return {"success": False,
                            "error": "Conversion ledger shape is invalid; reversal refused"}
                opposite_type = ("convert_in" if movement_type == "convert_out"
                                 else "convert_out")
                cursor = await db.execute("""
                    SELECT id, user_id, currency, amount
                    FROM transaction_ledger
                    WHERE guild_id = ? AND user_id = ? AND type = ?
                      AND reason IS ? AND source IS ? AND created_at = ?
                      AND reversed = 0
                    ORDER BY id
                """, (guild_id, user_id, opposite_type, original_reason,
                      source, created_at))
                candidates = await cursor.fetchall()
                # Conversion rows have no operation id. If same-user,
                # same-second conversions make the counterpart ambiguous,
                # refuse rather than risk pairing the wrong financial event.
                if len(candidates) != 1:
                    await db.execute("ROLLBACK")
                    return {"success": False,
                            "error": "Conversion counterpart is missing or ambiguous; reversal refused"}
                counterpart = candidates[0]
                counterpart_amount = int(counterpart[3] or 0)
                if (counterpart[1] != user_id or counterpart[2] == currency
                        or amount * counterpart_amount >= 0):
                    await db.execute("ROLLBACK")
                    return {"success": False,
                            "error": "Conversion counterpart is invalid; reversal refused"}
                claim_ids.append(counterpart[0])
                movements.append((counterpart[1], counterpart[2],
                                  -counterpart_amount))

            # Claim every marker before moving value. The write lock makes the
            # marker check-and-set atomic across dashboard and bot processes.
            for claim_id in claim_ids:
                cursor = await db.execute("""
                    UPDATE transaction_ledger
                    SET reversed = 1, reversed_at = CURRENT_TIMESTAMP, reversed_by = ?
                    WHERE id = ? AND guild_id = ? AND reversed = 0
                """, (reversed_by, claim_id, guild_id))
                if cursor.rowcount != 1:
                    await db.execute("ROLLBACK")
                    return {"success": False, "error": "Already reversed"}

            new_balances = {}
            for index, (affected_user, affected_currency, movement) in enumerate(movements):
                if affected_currency not in ("balance", "diamonds"):
                    await db.execute("ROLLBACK")
                    return {"success": False,
                            "error": f"Reversal not supported for currency '{affected_currency}'"}
                if movement > 0:
                    await db.execute(f"""
                        INSERT INTO economy (guild_id, user_id, {affected_currency})
                        VALUES (?, ?, ?)
                        ON CONFLICT(guild_id, user_id)
                        DO UPDATE SET {affected_currency} = {affected_currency} + ?
                    """, (guild_id, affected_user, movement, movement))
                else:
                    cursor = await db.execute(
                        f"UPDATE economy SET {affected_currency} = {affected_currency} + ? "
                        f"WHERE guild_id=? AND user_id=? AND {affected_currency} + ? >= 0",
                        (movement, guild_id, affected_user, movement))
                    if cursor.rowcount != 1:
                        await db.execute("ROLLBACK")
                        return {
                            "success": False,
                            "error": "User no longer has enough balance to reverse this"}
                cursor = await db.execute(
                    f"SELECT {affected_currency} FROM economy WHERE guild_id=? AND user_id=?",
                    (guild_id, affected_user))
                balance_row = await cursor.fetchone()
                balance = int(balance_row[0] or 0) if balance_row else 0
                new_balances[(affected_user, affected_currency)] = balance
                if movement_type in ("transfer_in", "transfer_out"):
                    other_user = (related_user_id if index == 0 else user_id)
                else:
                    other_user = None
                await db.execute("""
                    INSERT INTO transaction_ledger
                        (guild_id, user_id, currency, amount, balance_after,
                         type, reason, source, related_user_id)
                    VALUES (?, ?, ?, ?, ?, 'reversal', ?, 'ledger', ?)
                """, (guild_id, affected_user, affected_currency, movement, balance,
                      reason if index == 0 else f"{reason} (paired ledger {claim_ids[1]})",
                      other_user))
            await db.commit()
            return {"success": True, "new_balance": new_balances[(user_id, currency)]}
        except Exception:
            await db.execute("ROLLBACK")
            raise
