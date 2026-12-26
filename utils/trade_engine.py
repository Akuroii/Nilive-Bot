import hashlib
import json
import aiosqlite
from datetime import datetime, timezone
from database import DB_PATH

# ═══════════════════════════════════════════════════════════════════════
# TRADE SYSTEM (E3/E4-dependent — blocked until Dark verified both live
# on Railway; that verification landed this session, so this is the
# first build against them).
#
# Schema lives in this module's own ensure_trade_table(), NOT in
# database.py's init_db() — same pattern cogs/minigames.py already
# established for its three tables. Called from cogs/trade.py's
# cog_load(), same lifecycle Minigames uses.
#
# Currency legs reuse the SAME upsert shape utils/economy_safe.py uses
# (INSERT ... ON CONFLICT DO UPDATE) but inlined here rather than
# calling safe_credit/safe_deduct directly, because those each open
# their OWN connection/transaction — a trade needs both parties' both
# currencies and every offered item validated and moved inside ONE
# BEGIN IMMEDIATE, or a partial failure could leave one side paid and
# the other not. This is the same reasoning
# cogs/leveling.py::perform_leaderboard_reset() and
# utils/economy_safe.py::safe_convert() already document for their own
# multi-step atomic writes.
#
# Item legs are inlined for the same reason — utils/inventory.py's
# give_item()/remove_item() also each open their own connection.
#
# Ledger rows are written inside the SAME transaction as wallets, items,
# history and activity. A logging failure rolls the whole settlement back.
# ═══════════════════════════════════════════════════════════════════════

MAX_ITEM_LINES_PER_SIDE = 10


class TradeError(Exception):
    pass


async def ensure_trade_table():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS trade_history (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                user_a     INTEGER NOT NULL,
                user_b     INTEGER NOT NULL,
                offer_a    TEXT NOT NULL,
                offer_b    TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_th_guild
            ON trade_history(guild_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_th_users
            ON trade_history(guild_id, user_a, user_b)
        """)
        await db.commit()


def _empty_offer() -> dict:
    return {"coins": 0, "diamonds": 0, "items": {}}


def _validate_offer(offer: dict):
    if offer.get("coins", 0) < 0 or offer.get("diamonds", 0) < 0:
        raise TradeError("Offered coins/diamonds cannot be negative.")
    items = offer.get("items", {})
    if len(items) > MAX_ITEM_LINES_PER_SIDE:
        raise TradeError(f"A trade can only carry up to {MAX_ITEM_LINES_PER_SIDE} distinct items per side.")
    for name, qty in items.items():
        if qty <= 0:
            raise TradeError(f"Quantity for {name} must be positive.")
    if not (offer.get("coins") or offer.get("diamonds") or items):
        raise TradeError("An offer can't be completely empty.")


async def _read_balances_and_items(db, guild_id: int, user_id: int,
                                    item_names: list[str]) -> tuple[int, int, dict]:
    cursor = await db.execute(
        "SELECT balance, diamonds FROM economy WHERE guild_id=? AND user_id=?",
        (guild_id, user_id))
    row = await cursor.fetchone()
    balance = row[0] if row else 0
    diamonds = row[1] if row else 0

    items: dict[str, int] = {}
    if item_names:
        placeholders = ",".join("?" for _ in item_names)
        cursor = await db.execute(
            f"SELECT item_name, quantity FROM inventory_items "
            f"WHERE guild_id=? AND user_id=? AND item_name IN ({placeholders})",
            (guild_id, user_id, *item_names))
        for name, qty in await cursor.fetchall():
            items[name] = qty
    return balance, diamonds, items


async def _move_currency(db, guild_id: int, frm: int, to: int,
                          coins: int, diamonds: int):
    if coins:
        await db.execute("""
            INSERT INTO economy (guild_id, user_id, balance) VALUES (?, ?, -?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = balance - ?
        """, (guild_id, frm, coins, coins))
        await db.execute("""
            INSERT INTO economy (guild_id, user_id, balance) VALUES (?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = balance + ?
        """, (guild_id, to, coins, coins))
    if diamonds:
        await db.execute("""
            INSERT INTO economy (guild_id, user_id, diamonds) VALUES (?, ?, -?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET diamonds = diamonds - ?
        """, (guild_id, frm, diamonds, diamonds))
        await db.execute("""
            INSERT INTO economy (guild_id, user_id, diamonds) VALUES (?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET diamonds = diamonds + ?
        """, (guild_id, to, diamonds, diamonds))


async def _move_items(db, guild_id: int, frm: int, to: int, items: dict[str, int]):
    for name, qty in items.items():
        cursor = await db.execute(
            "SELECT item_type, metadata FROM inventory_items "
            "WHERE guild_id=? AND user_id=? AND item_name=?", (guild_id, frm, name))
        item_type, metadata = await cursor.fetchone()
        if metadata:
            try:
                payload = json.loads(metadata)
                if isinstance(payload, dict):
                    payload.pop("origin_op_id", None)
                    metadata = json.dumps(payload) if payload else None
            except (TypeError, ValueError):
                # Opaque legacy metadata remains intact; incompatible stacks
                # are refused by the preflight check.
                pass
        await db.execute("""
            UPDATE inventory_items SET quantity = quantity - ?, updated_at = CURRENT_TIMESTAMP
            WHERE guild_id=? AND user_id=? AND item_name=?
        """, (qty, guild_id, frm, name))
        # Traded units leave the sender's stack, so they also leave any
        # level-reward grant they came from. Without this the sender's
        # `remaining_quantity` would keep claiming units they no longer hold,
        # and a later reset could deduct the receiver's or a quest's items.
        from utils.inventory import _consume_provenance
        await _consume_provenance(db, guild_id, frm, name, qty)
        await db.execute("""
            INSERT INTO inventory_items
                (guild_id, user_id, item_name, item_type, quantity, metadata, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'trade', CURRENT_TIMESTAMP)
            ON CONFLICT(guild_id, user_id, item_name) DO UPDATE SET
                item_type  = CASE WHEN quantity > 0 THEN item_type ELSE excluded.item_type END,
                metadata   = CASE WHEN quantity > 0 THEN metadata ELSE excluded.metadata END,
                quantity   = quantity + ?,
                updated_at = CURRENT_TIMESTAMP
        """, (guild_id, to, name, item_type, qty, metadata, qty))


async def _trade_item_conflict(db, guild_id: int, sender: int, receiver: int,
                               items: dict[str, int]) -> str | None:
    """Reject timed, equipped, or incompatible same-name inventory stacks."""
    for name in items:
        cursor = await db.execute(
            "SELECT id,item_type,metadata,quantity FROM inventory_items "
            "WHERE guild_id=? AND user_id=? AND item_name=?",
            (guild_id, sender, name))
        origin = await cursor.fetchone()
        if not origin:
            return f"{name} is no longer available."
        if origin[1] == "temp_role":
            return f"Timed ownership ({name}) cannot be traded."
        cursor = await db.execute(
            "SELECT 1 FROM equipped_roles WHERE guild_id=? AND user_id=? "
            "AND item_name=? AND (entry_key IS NULL OR entry_key='' OR entry_key=?) "
            "UNION ALL SELECT 1 FROM equipped_titles WHERE guild_id=? AND user_id=? "
            "AND item_name=? LIMIT 1",
            (guild_id, sender, name, f"i:{origin[0]}", guild_id, sender, name))
        if await cursor.fetchone():
            return f"Unequip {name} before trading it."
        cursor = await db.execute(
            "SELECT item_type,metadata,quantity FROM inventory_items "
            "WHERE guild_id=? AND user_id=? AND item_name=?",
            (guild_id, receiver, name))
        target = await cursor.fetchone()
        if target and int(target[2] or 0) > 0:
            try:
                first = json.loads(origin[2]) if origin[2] else {}
                second = json.loads(target[1]) if target[1] else {}
            except (TypeError, ValueError):
                return f"Cannot verify whether {name} stacks are compatible."
            # A Shop op marker describes the last write, not an item property.
            if isinstance(first, dict):
                first.pop("origin_op_id", None)
            if isinstance(second, dict):
                second.pop("origin_op_id", None)
            if origin[1] != target[0] or first != second:
                return f"{name} conflicts with the recipient's existing item."
    return None


async def execute_trade(guild_id: int, user_a: int, offer_a: dict,
                         user_b: int, offer_b: dict,
                         reason: str = "Player trade",
                         idempotency_key: str | None = None,
                         weekly_quota: int | None = None) -> dict:
    if user_a == user_b:
        raise TradeError("Cannot trade with yourself.")
    # Always acquire the two member locks in ID order, before SQLite.
    from utils.equip_engine import slot_lock
    first, second = sorted((int(user_a), int(user_b)))
    async with slot_lock(guild_id, first):
        async with slot_lock(guild_id, second):
            return await _execute_trade_locked(guild_id, user_a, offer_a,
                                               user_b, offer_b, reason,
                                               idempotency_key,
                                               weekly_quota)


async def _execute_trade_locked(guild_id: int, user_a: int, offer_a: dict,
                                 user_b: int, offer_b: dict,
                                 reason: str = "Player trade",
                         idempotency_key: str | None = None,
                         weekly_quota: int | None = None) -> dict:
    """
    offer_a / offer_b: {"coins": int, "diamonds": int, "items": {name: qty}}
    Everything in offer_a moves from user_a to user_b, and vice versa
    for offer_b — a simultaneous two-way swap. Re-validates both
    parties' live balances/inventory INSIDE the transaction (not just
    at UI-build time), since Discord button clicks can land minutes
    after either side last had those funds/items. Fully atomic: either
    every leg lands or none do.
    """
    _validate_offer(offer_a)
    _validate_offer(offer_b)
    if user_a == user_b:
        raise TradeError("Cannot trade with yourself.")

    # Resolved up-front (before the write transaction) so the "no longer
    # has enough X" errors below can name this guild's currencies instead
    # of the defaults.
    from utils.currency import get_currency_config, currency_name_for
    _cur = await get_currency_config(guild_id)
    coin_name = currency_name_for(_cur, "coins")
    gem_name = currency_name_for(_cur, "diamonds")

    # No schema change: a deterministic trade identity is persisted in the
    # existing ledger reason field. BEGIN IMMEDIATE makes the check and insert
    # one operation across processes. Item-only trades use activity's durable
    # event_key for the same purpose.
    identity = None
    if idempotency_key:
        canonical = json.dumps([guild_id, user_a, offer_a, user_b, offer_b],
                               sort_keys=True, separators=(",", ":"))
        identity = hashlib.sha256(
            (str(idempotency_key) + "|" + canonical).encode()).hexdigest()
        prefix = f"trade-key:{identity}:trade:"

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            if identity:
                cursor = await db.execute(
                    "SELECT reason FROM transaction_ledger "
                    "WHERE guild_id=? AND source='trade' AND reason LIKE ? "
                    "ORDER BY id LIMIT 1", (guild_id, prefix + "%"))
                prior = await cursor.fetchone()
                if prior:
                    try:
                        prior_id = int(prior[0][len(prefix):].split("|", 1)[0])
                    except (ValueError, IndexError):
                        raise TradeError("Trade identity exists but its receipt is invalid")
                    await db.rollback()
                    return {"success": True, "trade_id": prior_id,
                            "duplicate": True}
                if any(offer.get("items") for offer in (offer_a, offer_b)):
                    cursor = await db.execute(
                        "SELECT event_key FROM inventory_activity WHERE guild_id=? "
                        "AND event_key LIKE ? ORDER BY id LIMIT 1",
                        (guild_id, f"trade:{identity}:%"))
                    activity = await cursor.fetchone()
                    if activity:
                        try:
                            prior_id = int(activity[0].split(":")[2])
                        except (ValueError, IndexError):
                            raise TradeError("Trade identity exists but its receipt is invalid")
                        cursor = await db.execute(
                            "SELECT id FROM trade_history WHERE id=? AND guild_id=? "
                            "AND user_a=? AND user_b=? AND offer_a=? AND offer_b=?",
                            (prior_id, guild_id, user_a, user_b,
                             json.dumps(offer_a), json.dumps(offer_b)))
                        prior = await cursor.fetchone()
                        await db.rollback()
                        if not prior:
                            raise TradeError("Trade activity exists without a receipt")
                        return {"success": True, "trade_id": prior_id,
                                "duplicate": True}
            # Weekly quota, re-checked INSIDE this BEGIN IMMEDIATE and right
            # before anything moves. The /trade gate only reserves a slot at
            # session open; without this, several sessions opened while under
            # the limit could all settle and blow past it. Counting inside the
            # write transaction makes "count and settle" one operation, so
            # concurrent settlements serialize instead of racing. The window
            # is computed from the clock at settlement time, so a session
            # held across Friday midnight uses the new week's quota.
            if weekly_quota and int(weekly_quota) > 0:
                limit = int(weekly_quota)
                now_utc = datetime.now(timezone.utc)
                start_iso, end_iso = cairo_week_window(now_utc)
                blocked = []
                for member_id in (user_a, user_b):
                    used = await _count_week_rows(db, guild_id, member_id,
                                                  start_iso, end_iso)
                    if used >= limit:
                        blocked.append({"user_id": member_id, "used": used})
                if blocked:
                    await db.rollback()
                    return {
                        "success": False,
                        "quota": {
                            "limit": limit,
                            "blocked": blocked,
                            "window_start": start_iso,
                            "window_end": end_iso,
                        },
                        "error": "Weekly trade limit reached",
                    }

            a_bal, a_gems, a_items = await _read_balances_and_items(
                db, guild_id, user_a, list(offer_a.get("items", {}).keys()))
            b_bal, b_gems, b_items = await _read_balances_and_items(
                db, guild_id, user_b, list(offer_b.get("items", {}).keys()))

            if a_bal < offer_a.get("coins", 0):
                await db.execute("ROLLBACK")
                return {"success": False, "error": f"<@{user_a}> no longer has enough {coin_name}."}
            if a_gems < offer_a.get("diamonds", 0):
                await db.execute("ROLLBACK")
                return {"success": False, "error": f"<@{user_a}> no longer has enough {gem_name}."}
            for name, qty in offer_a.get("items", {}).items():
                if a_items.get(name, 0) < qty:
                    await db.execute("ROLLBACK")
                    return {"success": False, "error": f"<@{user_a}> no longer has {qty}x {name}."}

            if b_bal < offer_b.get("coins", 0):
                await db.execute("ROLLBACK")
                return {"success": False, "error": f"<@{user_b}> no longer has enough {coin_name}."}
            if b_gems < offer_b.get("diamonds", 0):
                await db.execute("ROLLBACK")
                return {"success": False, "error": f"<@{user_b}> no longer has enough {gem_name}."}
            for name, qty in offer_b.get("items", {}).items():
                if b_items.get(name, 0) < qty:
                    await db.execute("ROLLBACK")
                    return {"success": False, "error": f"<@{user_b}> no longer has {qty}x {name}."}

            for sender, receiver, offer in ((user_a, user_b, offer_a),
                                             (user_b, user_a, offer_b)):
                conflict = await _trade_item_conflict(
                    db, guild_id, sender, receiver, offer.get("items", {}))
                if conflict:
                    await db.rollback()
                    return {"success": False, "error": conflict}

            await _move_currency(db, guild_id, user_a, user_b,
                                  offer_a.get("coins", 0), offer_a.get("diamonds", 0))
            await _move_currency(db, guild_id, user_b, user_a,
                                  offer_b.get("coins", 0), offer_b.get("diamonds", 0))
            await _move_items(db, guild_id, user_a, user_b, offer_a.get("items", {}))
            await _move_items(db, guild_id, user_b, user_a, offer_b.get("items", {}))

            now = datetime.now(timezone.utc).isoformat()
            cursor = await db.execute("""
                INSERT INTO trade_history
                    (guild_id, user_a, user_b, offer_a, offer_b, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (guild_id, user_a, user_b,
                  json.dumps(offer_a), json.dumps(offer_b), now))
            trade_id = cursor.lastrowid
            from utils.inventory_activity import record_activity
            for sender, receiver, offer in ((user_a, user_b, offer_a),
                                             (user_b, user_a, offer_b)):
                for name, qty in offer.get("items", {}).items():
                    for member, other, kind in ((sender, receiver, "trade_sent"),
                                                (receiver, sender, "trade_received")):
                        await record_activity(
                            db, guild_id=guild_id, user_id=member,
                            event_type=kind, item_name=name, quantity=qty,
                            source="trade", related_user_id=other,
                            event_key=(f"trade:{identity}:{trade_id}:{member}:{kind}:{name}" if identity
                                             else f"trade:{trade_id}:{member}:{kind}:{name}"))

            # Exact post-move balances, read before commit. Every ledger leg
            # joins this transaction so failure cannot leave a committed trade
            # with a missing/partial audit trail.
            new_a_bal, new_a_gems, _ = await _read_balances_and_items(db, guild_id, user_a, [])
            new_b_bal, new_b_gems, _ = await _read_balances_and_items(db, guild_id, user_b, [])
            from utils.ledger import log_transaction
            ledger_reason = (f"trade-key:{identity}:trade:{trade_id}|"
                             if identity else "") + reason
            for sender, receiver, offer, s_bal, s_gems, r_bal, r_gems in (
                    (user_a, user_b, offer_a, new_a_bal, new_a_gems, new_b_bal, new_b_gems),
                    (user_b, user_a, offer_b, new_b_bal, new_b_gems, new_a_bal, new_a_gems)):
                for currency, column, amount, s_after, r_after in (
                        ("balance", "coins", offer.get("coins", 0), s_bal, r_bal),
                        ("diamonds", "diamonds", offer.get("diamonds", 0), s_gems, r_gems)):
                    if amount:
                        await log_transaction(
                            guild_id, sender, currency, -amount, s_after,
                            type="transfer_out", reason=ledger_reason,
                            source="trade", related_user_id=receiver, db=db)
                        await log_transaction(
                            guild_id, receiver, currency, amount, r_after,
                            type="transfer_in", reason=ledger_reason,
                            source="trade", related_user_id=sender, db=db)

            await db.commit()
        except Exception:
            await db.execute("ROLLBACK")
            raise

    return {"success": True, "trade_id": trade_id}


# ─── Weekly trade quota ─────────────────────────────────────────────────
# Policy (approved): a member may complete at most WEEKLY_TRADE_LIMIT trades
# per Cairo calendar week, Saturday 00:00 Cairo -> next Saturday 00:00
# Cairo, shared across the whole guild (not per partner), with no
# carry-over of unused slots.
#
# The week is read straight off trade_history.created_at — no per-member
# counter and no reset job, so there is nothing to drift out of sync and no
# schema change. utils/timezone.py owns the boundaries (Africa/Cairo, DST
# aware).
#
# Timestamps are compared with julianday() on BOTH sides. trade_history
# holds two shapes of timestamp: this module writes
# ``datetime.now(timezone.utc).isoformat()`` ("2026-12-25T10:00:00+00:00")
# and older/bot-era rows carry SQLite's CURRENT_TIMESTAMP text
# ("2026-12-25 10:00:00"). Those two shapes do not sort together as plain
# text (the space separator sorts before "T"), so a text comparison
# silently miscounts legacy rows. julianday() parses both shapes to the
# same instant. trade_history has no index on created_at today, so the
# conversion costs nothing that could otherwise be saved.
def cairo_week_window(now: datetime | None = None) -> tuple[str, str]:
    """The (start, end) ISO instants of the Cairo week containing ``now``.

    Returned as ISO-8601 strings so they can be bound as SQL parameters.
    ``end`` is the exclusive upper bound (next Saturday 00:00 Cairo).
    """
    from utils.timezone import cairo_week_bounds
    start, end = cairo_week_bounds(now)
    return start.isoformat(), end.isoformat()


async def _count_week_rows(db, guild_id: int, user_id: int,
                           start_iso: str, end_iso: str) -> int:
    """Count ``user_id``'s completed trades in one window on an open
    connection, so the caller can run it inside its own transaction."""
    cursor = await db.execute(
        """
        SELECT COUNT(*) FROM trade_history
        WHERE guild_id = ? AND (user_a = ? OR user_b = ?)
          AND julianday(created_at) >= julianday(?)
          AND julianday(created_at) < julianday(?)
        """,
        (guild_id, user_id, user_id, start_iso, end_iso),
    )
    row = await cursor.fetchone()
    return row[0] if row else 0


async def count_week_trades(guild_id: int, user_id: int,
                            now: datetime | None = None) -> int:
    """Completed trades of ``user_id`` in the current Cairo week."""
    start_iso, end_iso = cairo_week_window(now)
    async with aiosqlite.connect(DB_PATH) as db:
        return await _count_week_rows(db, guild_id, user_id, start_iso, end_iso)


async def count_recent_trades(guild_id: int, user_id: int, days: int = 7) -> int:
    """Rolling-window count of completed trades involving ``user_id``.

    Kept for callers/tests that still ask for a trailing window, but the
    /trade gate no longer uses it: the approved policy is 4 trades per
    Cairo calendar week (count_week_trades), not a rolling window. The
    julianday() form fixes the mixed-timestamp comparison described above.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT COUNT(*) FROM trade_history
            WHERE guild_id = ? AND (user_a = ? OR user_b = ?)
              AND julianday(created_at) >= julianday('now', ?)
            """,
            (guild_id, user_id, user_id, f"-{int(days)} days"),
        )
        row = await cursor.fetchone()
    return row[0] if row else 0


def _parse_offer(raw) -> tuple[dict, bool]:
    """Decode one trade_history offer blob as (offer, corrupt).

    /trade_history renders every stored offer, so a single unreadable row
    (an interrupted write, or a row from an older shape) must not raise a
    traceback and hide the member's whole history. A corrupt side degrades
    to an empty offer and the caller can flag the row.
    """
    try:
        parsed = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}, True
    if not isinstance(parsed, dict):
        return {}, True
    return parsed, False


async def get_trade_history(guild_id: int, user_id: int = None, limit: int = 50) -> list[dict]:
    query = """
        SELECT id, user_a, user_b, offer_a, offer_b, created_at
        FROM trade_history WHERE guild_id = ?
    """
    params: list = [guild_id]
    if user_id:
        query += " AND (user_a = ? OR user_b = ?)"
        params += [user_id, user_id]
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()

    history = []
    for r in rows:
        offer_a, bad_a = _parse_offer(r[3])
        offer_b, bad_b = _parse_offer(r[4])
        history.append({
            "id": r[0], "user_a": r[1], "user_b": r[2],
            "offer_a": offer_a, "offer_b": offer_b,
            "created_at": r[5], "corrupt": bad_a or bad_b,
        })
    return history
