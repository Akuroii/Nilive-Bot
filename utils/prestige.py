"""
Finalized Prestige system.

This module is the SINGLE source of truth for Prestige state, the
permanent/effective tier calculation, the per-tier currency multipliers,
the Shop purchase path, and the cosmetic Discord-role sync. It replaces the
obsolete XP/level-gated "/prestige reset" mechanic that used to live in
utils/xp_calculator.py (which is intentionally no longer wired to any
command).

Design rules (locked with product):
  * Exactly 6 tiers: I → VI.
  * Permanent progression is I → V only, strictly sequential, no skipping.
  * A user has ONE permanent Prestige state (stored on levels.prestige,
    clamped to 0..5) AND one owned inventory item per tier (I–V, VI) in
    inventory_items (item_type='prestige', quantity 1, metadata prestige_tier
    + equipped flag). Inventory ownership is the manual equip source; economic
    progression (levels.prestige + VI activation) is independent of equip.
  * I–V are purchased through the Shop using Coins. Purchasing resets the
    user's Coins balance to 0; Level, XP and Diamonds are untouched. Purchase
    atomically creates an unequipped prestige inventory item (same TX as
    levels update). Purchase never grants Discord role automatically.
  * VI is a FREE Booster-only Shop activation, never written to levels.prestige.
    Activation atomically creates an unequipped prestige VI inventory item.
    It has no stock, level, role or balance requirement. Confirmed full unboost
    (premium_since is None) removes VI inventory item + activation + Discord
    role (if equipped). Partial boost reduction preserves VI. Reboost needs
    fresh explicit activation. Roles preserved if independently entitled.
  * Discord roles are cosmetic/representational only and are NEVER the
    source of Prestige or its multiplier. Equip/Unequip is manual via
    /inventory Prestige tab; each tier independently equippable, multiple
    I–V roles may coexist, no stacking of multipliers (highest effective tier
    determines single multiplier).

Currency naming: internally the project uses ``balance`` (coins) and
``diamonds`` columns; the display name comes from guild_settings.currency_name
via cogs/shop + cogs/economy. This module never hardcodes a display name.
"""
import json
import aiosqlite
from datetime import datetime, timezone
from database import DB_PATH

MAX_PERMANENT_TIER = 5   # Prestige V is the highest purchasable permanent tier
BOOSTER_TIER = 6         # Prestige VI (temporary Booster entitlement)
TIERS = (1, 2, 3, 4, 5, 6)

PRESTIGE_ITEM_TYPE = "prestige"

# Locked defaults, used to seed a guild's config on first read so a fresh
# install already has a complete, valid set of multipliers.
DEFAULT_TIER_MULTIPLIERS = {
    1: {"coins": 1.0, "diamonds": 1.0},
    2: {"coins": 1.0, "diamonds": 1.0},
    3: {"coins": 1.0, "diamonds": 1.0},
    4: {"coins": 1.0, "diamonds": 1.0},
    5: {"coins": 1.2, "diamonds": 1.1},
    6: {"coins": 1.3, "diamonds": 1.2},
}

_ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V", 6: "VI"}


class PrestigeError(Exception):
    """Raised on any invalid Prestige operation; message is user-facing."""


def tier_label(tier: int) -> str:
    return _ROMAN.get(int(tier), str(tier))


PRESTIGE_CANONICAL_NAMES = {t: f"Prestige {tier_label(t)}" for t in TIERS}

PRESTIGE_WARNING_EMOJI = "<a:warning:1576409585596760177>"


def _parse_prestige_meta(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return json.loads(raw) or {}
        except Exception:
            return {}
    return {}


async def _prestige_rows_for_user(guild_id: int, user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT id, item_name, metadata, quantity FROM inventory_items "
            "WHERE guild_id=? AND user_id=? AND item_type=?",
            (guild_id, user_id, PRESTIGE_ITEM_TYPE),
        )
        return await cursor.fetchall()


def _find_prestige_entry(rows, tier: int):
    for rid, iname, meta_raw, qty in rows:
        if not qty or int(qty) <= 0:
            continue
        meta = _parse_prestige_meta(meta_raw)
        try:
            t = int(meta.get("prestige_tier"))
        except Exception:
            continue
        if t == int(tier):
            return rid, iname, meta
    return None


async def _set_prestige_equipped(guild_id: int, user_id: int, tier: int, equipped: bool) -> bool:
    rows = await _prestige_rows_for_user(guild_id, user_id)
    found = _find_prestige_entry(rows, tier)
    if not found:
        return False
    rid, iname, meta = found
    meta = dict(meta)
    meta["prestige_tier"] = int(tier)
    meta["equipped"] = bool(equipped)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE inventory_items SET metadata=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (json.dumps(meta), rid),
        )
        await db.commit()
    return True


async def get_owned_prestige_tiers(guild_id: int, user_id: int) -> dict:
    """Return {tier: {item_name, equipped, quantity}} for owned prestige items."""
    rows = await _prestige_rows_for_user(guild_id, user_id)
    out = {}
    for rid, iname, meta_raw, qty in rows:
        if not qty or int(qty) <= 0:
            continue
        meta = _parse_prestige_meta(meta_raw)
        try:
            t = int(meta.get("prestige_tier"))
        except Exception:
            continue
        if t in TIERS:
            out[t] = {"item_name": iname, "equipped": bool(meta.get("equipped")), "quantity": int(qty), "id": rid, "metadata": meta}
    return out


def _is_prestige_item(entry: dict) -> bool:
    if entry.get("item_type") == PRESTIGE_ITEM_TYPE:
        return True
    meta = entry.get("metadata") or {}
    if isinstance(meta, str):
        meta = _parse_prestige_meta(meta)
    try:
        return int(meta.get("prestige_tier", 0)) in TIERS and entry.get("item_type") == PRESTIGE_ITEM_TYPE
    except Exception:
        return False


def is_booster(member) -> bool:
    """A member is a booster iff Discord reports premium_since (None = not)."""
    return bool(member is not None and getattr(member, "premium_since", None))


async def _resolve_member(bot, guild_id: int, user_id: int, *, raise_not_found=False):
    """Use the live guild cache, falling back to a Discord member fetch."""
    if bot is None:
        return None
    guild = bot.get_guild(guild_id)
    if guild is None:
        return None
    member = guild.get_member(user_id)
    if member is None and hasattr(guild, "fetch_member"):
        try:
            member = await guild.fetch_member(user_id)
        except Exception as exc:
            if raise_not_found:
                from discord import NotFound
                if isinstance(exc, NotFound):
                    raise
            member = None
    return member


async def _resolve_booster(bot, guild_id: int, user_id: int) -> bool:
    return is_booster(await _resolve_member(bot, guild_id, user_id))


# ── Config ──────────────────────────────────────────────────────────────

async def _seed_tier_rows(db, guild_id: int) -> None:
    """Insert the default 6 rows for a guild that has none yet (lazy seed)."""
    for tier in TIERS:
        d = DEFAULT_TIER_MULTIPLIERS[tier]
        await db.execute(
            """
            INSERT OR IGNORE INTO prestige_tiers
                (guild_id, tier, coins_multiplier, diamonds_multiplier)
            VALUES (?, ?, ?, ?)
            """,
            (guild_id, tier, d["coins"], d["diamonds"]),
        )


async def get_prestige_config(guild_id: int) -> dict:
    """
    Returns {guild_id, enabled, tiers: {tier: {coins, diamonds}}}.
    Seeds the default tier rows once (only when a guild has no rows yet),
    so reads never write after the first time.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        enabled_row = await (
            await db.execute(
                "SELECT enabled FROM prestige_config WHERE guild_id = ?",
                (guild_id,),
            )
        ).fetchone()
        enabled = enabled_row[0] if enabled_row and enabled_row[0] is not None else 1

        count_row = await (
            await db.execute(
                "SELECT COUNT(*) FROM prestige_tiers WHERE guild_id = ?",
                (guild_id,),
            )
        ).fetchone()
        if (count_row[0] if count_row else 0) == 0:
            await _seed_tier_rows(db, guild_id)
            await db.commit()

        cursor = await db.execute(
            """
            SELECT tier, coins_multiplier, diamonds_multiplier
            FROM prestige_tiers WHERE guild_id = ? ORDER BY tier ASC
            """,
            (guild_id,),
        )
        rows = await cursor.fetchall()

    tiers = {
        r[0]: {"coins": r[1], "diamonds": r[2]}
        for r in rows
    }
    return {"guild_id": guild_id, "enabled": enabled, "tiers": tiers}


async def set_prestige_multipliers(guild_id: int, enabled=None,
                                    tiers: dict | None = None) -> None:
    """
    Admin/dashboard write path. ``enabled`` toggles the whole system; tiers is
    a {tier: {coins, diamonds}} mapping. Both are optional so a single
    dashboard save can update either without clobbering the other.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        if enabled is not None:
            await db.execute(
                """
                INSERT INTO prestige_config (guild_id, enabled, min_level)
                VALUES (?, ?, 0)
                ON CONFLICT(guild_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (guild_id, 1 if enabled else 0),
            )
        if tiers:
            for tier, m in tiers.items():
                coins = float(m.get("coins", 1.0))
                diamonds = float(m.get("diamonds", 1.0))
                await db.execute(
                    """
                    INSERT INTO prestige_tiers
                        (guild_id, tier, coins_multiplier, diamonds_multiplier)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(guild_id, tier) DO UPDATE SET
                        coins_multiplier = excluded.coins_multiplier,
                        diamonds_multiplier = excluded.diamonds_multiplier
                    """,
                    (guild_id, int(tier), coins, diamonds),
                )
        await db.commit()


# ── State ───────────────────────────────────────────────────────────────

async def get_permanent_prestige(guild_id: int, user_id: int) -> int:
    """
    The user's ONE permanent Prestige tier, 0 (none) .. V (5).
    levels.prestige values above 5 are NOT rewritten/destroyed — they are
    safely clamped to 5 for every read/eligibility decision so legacy data
    from the old unbounded reset mechanic degrades gracefully instead of
    producing an invalid state.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT prestige FROM levels WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = await cursor.fetchone()
    prestige = row[0] if row and row[0] else 0
    return int(min(max(prestige, 0), MAX_PERMANENT_TIER))


def _utc_timestamp(value):
    """SQLite legacy UTC timestamps and Discord aware datetimes, without guessing."""
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


async def has_vi_activation(guild_id: int, user_id: int) -> bool:
    """Stored-state inspection only; use get_effective_prestige for entitlement."""
    async with aiosqlite.connect(DB_PATH) as db:
        row = await (await db.execute(
            "SELECT 1 FROM prestige_vi_activations WHERE guild_id=? AND user_id=?",
            (guild_id, user_id))).fetchone()
    return row is not None


async def _reconcile_vi_activation(db, guild_id, user_id, member, *, observed_at=None):
    # Missing context/fetch failure is NOT evidence of expiry. A bare boolean
    # cannot prove that this is the same boost session as the activation.
    if member is None or getattr(member, "id", None) != user_id:
        return False
    observed_at = observed_at or datetime.now(timezone.utc)
    row = await (await db.execute(
        "SELECT activated_at FROM prestige_vi_activations WHERE guild_id=? AND user_id=?",
        (guild_id, user_id))).fetchone()
    if row is None:
        return False
    # The cache may have advanced while SQLite was being awaited.
    guild = getattr(member, "guild", None)
    if guild is not None:
        if guild.id != guild_id:
            return False
        member = guild.get_member(user_id) or member
    if getattr(member, "id", None) != user_id or not hasattr(member, "premium_since"):
        return False
    started = _utc_timestamp(member.premium_since)
    now = datetime.now(timezone.utc)
    if member.premium_since is not None and (started is None or started > now):
        return False  # malformed/unverifiable context is not confirmed expiry
    activated = _utc_timestamp(row[0])
    if (started is not None and activated is not None
            and started <= activated <= now):
        return True
    # Preserve a cycle created after this observation began, even if it was
    # committed before SELECT. A later fresh lookup can reconcile it. Invalid
    # future timestamps are not legitimate cycles.
    if activated is not None and observed_at < activated <= now:
        return False
    # Compare-and-delete also protects replacement between SELECT and DELETE.
    await db.execute(
        "DELETE FROM prestige_vi_activations WHERE guild_id=? AND user_id=? AND activated_at IS ?",
        (guild_id, user_id, row[0]))
    return False


async def expire_vi_activation(guild_id, user_id, *, before):
    """Confirmed guild departure: revoke only activations predating the event.
    Also removes owned VI inventory item (equipped state irrelevant) so departure cleans both.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        row = await (await db.execute(
            "SELECT activated_at FROM prestige_vi_activations WHERE guild_id=? AND user_id=?",
            (guild_id, user_id))).fetchone()
        should_delete = False
        if row is not None:
            stamp = _utc_timestamp(row[0])
            if stamp is None or stamp <= before:
                await db.execute(
                    "DELETE FROM prestige_vi_activations WHERE guild_id=? AND user_id=? AND activated_at IS ?",
                    (guild_id, user_id, row[0]))
                should_delete = True
        # Also clean VI inventory if activation was removed or if orphan VI remains (full unboost)
        # Use separate check: if no activation but VI inventory exists, treat as stale if before is recent? For departure, any VI inventory is stale.
        # For this expire path (confirmed NotFound departure), any VI inventory is removed.
        if should_delete:
            # Remove VI inventory rows for this user
            try:
                vi_rows = await (await db.execute(
                    "SELECT id, metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type=?",
                    (guild_id, user_id, PRESTIGE_ITEM_TYPE))).fetchall()
                for rid, meta_raw in vi_rows:
                    try:
                        meta = json.loads(meta_raw) if meta_raw else {}
                        if int(meta.get("prestige_tier", 0)) == BOOSTER_TIER:
                            await db.execute("DELETE FROM inventory_items WHERE id=?", (rid,))
                    except Exception:
                        continue
                await db.commit()
            except Exception as e:
                print(f"[PRESTIGE] VI inventory cleanup on expire failed: {e}")
                try:
                    await db.commit()
                except Exception:
                    pass
        else:
            # If no activation row, still check for orphan VI inventory on departure (full unboost without activation record)
            # For expire case (member not found), we consider any VI ownership stale.
            try:
                vi_rows2 = await (await db.execute(
                    "SELECT id, metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type=?",
                    (guild_id, user_id, PRESTIGE_ITEM_TYPE))).fetchall()
                has_vi = any(int((json.loads(m) if m else {}).get("prestige_tier", 0)) == BOOSTER_TIER for _, m in vi_rows2)
                if has_vi:
                    for rid, meta_raw in vi_rows2:
                        try:
                            meta = json.loads(meta_raw) if meta_raw else {}
                            if int(meta.get("prestige_tier", 0)) == BOOSTER_TIER:
                                await db.execute("DELETE FROM inventory_items WHERE id=?", (rid,))
                        except Exception:
                            continue
                    await db.commit()
            except Exception:
                pass


async def get_effective_prestige(guild_id: int, user_id: int,
                                  is_booster=None, bot=None, *, member=None) -> int:
    """VI requires activation in the CURRENT boost session. Unknown context
    returns permanent state without destructive cleanup. Legacy boolean hints
    never establish session identity; callers should pass member or bot.
    Verified expiry/session change removes stale activation, not permanent tier.
    """
    observed_at = datetime.now(timezone.utc)
    permanent = await get_permanent_prestige(guild_id, user_id)
    if member is None:
        member = await _resolve_member(bot, guild_id, user_id)
    else:
        guild = getattr(member, "guild", None)
        if guild is not None:
            if guild.id != guild_id:
                return permanent
            current = guild.get_member(user_id)
            if current is None:
                # An event/interaction snapshot may predate a new session.
                # Without a cache entry, refresh rather than trusting it.
                try:
                    current = await guild.fetch_member(user_id)
                except Exception:
                    return permanent  # unknown: neither grant nor erase VI
            member = current
    async with aiosqlite.connect(DB_PATH) as db:
        active = await _reconcile_vi_activation(db, guild_id, user_id, member, observed_at=observed_at)
        await db.commit()
    return BOOSTER_TIER if active else permanent


async def get_effective_prestige_multipliers(guild_id: int, user_id: int,
                                              is_booster=None, bot=None, *, member=None) -> dict:
    """
    {coins, diamonds} for the user's effective Prestige tier. Returns 1.0/1.0
    when Prestige is disabled globally.
    """
    config = await get_prestige_config(guild_id)
    if not config.get("enabled", 1):
        return {"coins": 1.0, "diamonds": 1.0}
    tier = await get_effective_prestige(guild_id, user_id, is_booster, bot, member=member)
    tiers = config.get("tiers", {})
    t = tiers.get(tier) or DEFAULT_TIER_MULTIPLIERS.get(tier)
    if not t:
        return {"coins": 1.0, "diamonds": 1.0}
    return {
        "coins": float(t.get("coins", 1.0)),
        "diamonds": float(t.get("diamonds", 1.0)),
    }


async def get_prestige_earn_multiplier(guild_id: int, user_id: int,
                                        currency: str,
                                        is_booster=None, bot=None, *, member=None) -> float:
    """
    Multiplier for one currency at earn-time. currency is the project's
    internal column name: 'balance' → coins, 'diamonds' → diamonds.
    Anything unrecognised returns 1.0. Never changes deductions/transfers.
    """
    if currency == "balance":
        key = "coins"
    elif currency == "diamonds":
        key = "diamonds"
    else:
        return 1.0
    mults = await get_effective_prestige_multipliers(guild_id, user_id,
                                                     is_booster, bot, member=member)
    return float(mults.get(key, 1.0))


# ── Purchase (Shop I–V) ─────────────────────────────────────────────────

async def purchase_prestige(guild_id: int, user_id: int, target_tier: int,
                             min_coins: int, *, item_name: str = "Prestige",
                             item_id=None, display_name: str | None = None) -> dict:
    """
    Atomically purchase one permanent Prestige tier (I–V).

    Enforced on the backend (never trusted to the UI):
      * tier must be 1..5;
      * Prestige must be enabled;
      * tier must be exactly the next sequential tier (no skip, no re-buy);
      * the user must have at least ``min_coins`` (the shop item's coin price).

    On success: Coins balance is set to 0; Level/XP/Diamonds are untouched;
    a purchase_history + transaction_ledger row are written. Prestige is NOT
    written to inventory_items and is NOT delivered through the reward engine.

    Returns a dict describing the purchase; raises PrestigeError (user-facing
    message) on any validation failure.
    """
    target_tier = int(target_tier)
    if target_tier not in (1, 2, 3, 4, 5):
        raise PrestigeError("Invalid Prestige tier.")

    # Resolved BEFORE the write transaction opens: the display name comes
    # from the guild's currency config, and reading it on a second
    # connection while this one holds a write lock is avoidable.
    from utils.currency import get_currency_config, currency_name_for
    balance_name = currency_name_for(
        await get_currency_config(guild_id), "coins")

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cfg_row = await (
                await db.execute(
                    "SELECT enabled FROM prestige_config WHERE guild_id = ?",
                    (guild_id,),
                )
            ).fetchone()
            enabled = cfg_row[0] if cfg_row and cfg_row[0] is not None else 1
            if not enabled:
                await db.execute("ROLLBACK")
                raise PrestigeError("Prestige is not enabled on this server.")

            level_row = await (
                await db.execute(
                    "SELECT prestige FROM levels WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                )
            ).fetchone()
            permanent = int(level_row[0] if level_row and level_row[0] else 0)
            permanent = int(min(max(permanent, 0), MAX_PERMANENT_TIER))

            if target_tier == permanent:
                await db.execute("ROLLBACK")
                raise PrestigeError(
                    f"You already own Prestige {tier_label(target_tier)}.")
            if permanent >= MAX_PERMANENT_TIER:
                await db.execute("ROLLBACK")
                raise PrestigeError(
                    f"You've reached the maximum permanent Prestige "
                    f"({tier_label(MAX_PERMANENT_TIER)}).")
            if target_tier != permanent + 1:
                next_tier = permanent + 1
                await db.execute("ROLLBACK")
                raise PrestigeError(
                    f"You must purchase Prestige {tier_label(next_tier)} next "
                    f"(you're at Prestige {tier_label(permanent)}).")

            bal_row = await (
                await db.execute(
                    "SELECT balance FROM economy WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                )
            ).fetchone()
            balance = bal_row[0] if bal_row and bal_row[0] else 0
            if balance < min_coins:
                await db.execute("ROLLBACK")
                raise PrestigeError(
                    f"You need at least {min_coins:,} {balance_name} to "
                    f"purchase Prestige {tier_label(target_tier)} (you "
                    f"have {balance:,}).")

            old_balance = balance

            # Reset the Coins balance to 0. Level/XP/Diamonds untouched.
            await db.execute(
                "UPDATE economy SET balance = 0 WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )

            # Set the permanent Prestige tier. An existing levels row keeps
            # its xp/level (the ON CONFLICT only updates prestige).
            await db.execute(
                """
                INSERT INTO levels (guild_id, user_id, xp, level, prestige)
                VALUES (?, ?, 0, 0, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    prestige = excluded.prestige
                """,
                (guild_id, user_id, target_tier),
            )

            # purchase_history.item_id is NOT NULL; default to 0 when the
            # caller didn't supply a real shop item id.
            if item_id is None:
                item_id = 0
            # The receipt records the purchase PRICE. Prestige I is Free, so
            # it records 0 even though the reset below still wipes Coins (the
            # wipe stays visible in the ledger). II-V keep recording the
            # pre-reset balance. Informational only: nothing reads this
            # column for the reset, rollback, tier or idempotency checks.
            price_paid = 0 if target_tier == 1 else old_balance
            await db.execute(
                """
                INSERT INTO purchase_history
                    (guild_id, user_id, user_display_name,
                     item_id, item_name, price_paid, currency_paid)
                VALUES (?, ?, ?, ?, ?, ?, 'balance')
                """,
                (guild_id, user_id, display_name or "",
                 item_id, item_name, price_paid),
            )

            # Atomic prestige ownership: create unequipped inventory item in
            # same TX as progression/balance/history. Never grants Discord role.
            canonical_name = PRESTIGE_CANONICAL_NAMES.get(target_tier, f"Prestige {tier_label(target_tier)}")
            meta = json.dumps({"prestige_tier": target_tier, "equipped": False})
            await db.execute(
                """
                INSERT INTO inventory_items
                    (guild_id, user_id, item_name, item_type, quantity, metadata, source, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, 'shop', CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, user_id, item_name) DO UPDATE SET
                    quantity = 1,
                    item_type = excluded.item_type,
                    metadata = excluded.metadata,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (guild_id, user_id, canonical_name, PRESTIGE_ITEM_TYPE, meta),
            )

            await db.commit()
        except PrestigeError:
            raise
        except Exception:
            await db.execute("ROLLBACK")
            raise

    # Ledger is written after commit (the project's established pattern —
    # safe_credit/safe_deduct do the same), so we never log within an open
    # write transaction.
    try:
        from utils.ledger import log_transaction
        await log_transaction(
            guild_id, user_id, "balance", -old_balance, 0,
            type="deduct",
            reason=f"Prestige purchase: {tier_label(target_tier)}",
            source="shop",
        )
    except Exception as e:
        print(f"[PRESTIGE] Ledger write failed for purchase: {e}")

    return {
        "success": True,
        "old_tier": permanent,
        "new_tier": target_tier,
        "old_balance": old_balance,
        "new_balance": 0,
        "item_name": item_name,
    }


# ── Booster-only Prestige VI (Shop activation) ───────────────────────────

async def activate_booster_prestige(guild_id: int, user_id: int,
                                     min_coins: int, *,
                                     item_name: str = "Prestige VI",
                                     item_id=None,
                                     display_name: str | None = None,
                                     is_booster=None, bot=None) -> dict:
    """Free, unmetered VI activation for a verified current Booster.

    Legacy caller price/name/boolean arguments confer no authority. There are
    no balance, stock, level or role requirements. Only canonical listing and
    current boost identity matter. State + zero-value receipt commit together.
    No economy, stock, inventory or financial-ledger writes occur here.
    """
    from utils.shop_validation import (
        ShopValidationError, integer, text, prestige_terms,
    )

    try:
        guild_id = integer(guild_id, "Server", minimum=1)
        user_id = integer(user_id, "Member", minimum=1)
        item_id = integer(item_id, "Shop listing", minimum=1)
    except ShopValidationError as exc:
        raise PrestigeError(str(exc)) from exc

    # Resolve external Discord state before taking SQLite's write lock. A
    # caller-supplied boolean never authorizes a purchase, even with no bot.
    member = await _resolve_member(bot, guild_id, user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        try:
            await db.execute("BEGIN IMMEDIATE")
            listing = await (await db.execute(
                "SELECT id,name,type,enabled,price,price_diamonds,prestige_tier "
                "FROM shop_items WHERE id=? AND guild_id=?",
                (item_id, guild_id),
            )).fetchone()
            if not listing or listing["enabled"] != 1:
                raise PrestigeError("Shop item not found or disabled on this server.")
            if listing["type"] != "prestige":
                raise PrestigeError("This listing is not a Prestige item.")
            item_name = text(listing["name"], "Shop item name", required=True)
            min_coins, tier = prestige_terms(
                listing["price"], listing["prestige_tier"], listing["price_diamonds"])
            if tier != BOOSTER_TIER:
                raise PrestigeError("This listing is not Prestige VI.")
            guild = bot.get_guild(guild_id) if bot is not None else None
            if guild is not None:
                member = guild.get_member(user_id) or member
            if not (member is not None and getattr(member, "id", None) == user_id
                    and getattr(member, "premium_since", None)):
                raise PrestigeError("Prestige VI is a Booster-only tier.")

            cfg = await (await db.execute(
                "SELECT enabled FROM prestige_config WHERE guild_id=?", (guild_id,),
            )).fetchone()
            if cfg is not None and cfg[0] == 0:
                raise PrestigeError("Prestige is not enabled on this server.")
            started = _utc_timestamp(member.premium_since)
            now = datetime.now(timezone.utc)
            if started is None or started > now:
                raise PrestigeError("Current Booster status could not be verified.")
            if await _reconcile_vi_activation(db, guild_id, user_id, member):
                raise PrestigeError("Prestige VI is already activated on your account.")
            await db.execute(
                "INSERT INTO prestige_vi_activations (guild_id,user_id,activated_at) VALUES (?,?,?)",
                (guild_id, user_id, now.isoformat(timespec="microseconds")))
            await db.execute(
                "INSERT INTO purchase_history (guild_id,user_id,user_display_name,"
                "item_id,item_name,price_paid,currency_paid) VALUES (?,?,?,?,?,?,'balance')",
                (guild_id, user_id, display_name or "", item_id, item_name, 0))
            # Atomic VI ownership: unequipped prestige VI item in same TX.
            canonical_vi = PRESTIGE_CANONICAL_NAMES.get(BOOSTER_TIER, "Prestige VI")
            vi_meta = json.dumps({"prestige_tier": BOOSTER_TIER, "equipped": False})
            await db.execute(
                """
                INSERT INTO inventory_items
                    (guild_id, user_id, item_name, item_type, quantity, metadata, source, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, 'shop', CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, user_id, item_name) DO UPDATE SET
                    quantity = 1,
                    item_type = excluded.item_type,
                    metadata = excluded.metadata,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (guild_id, user_id, canonical_vi, PRESTIGE_ITEM_TYPE, vi_meta),
            )
            await db.commit()
        except BaseException as exc:
            await db.rollback()
            if isinstance(exc, PrestigeError):
                raise
            if isinstance(exc, ShopValidationError):
                raise PrestigeError(str(exc)) from exc
            if isinstance(exc, Exception):
                import logging
                logging.getLogger(__name__).exception("VI purchase rolled back")
                raise PrestigeError("Purchase could not be completed. No coins were spent. Please try again.") from exc
            raise  # cancellation must also roll back, but must not be swallowed

    return {"success": True, "new_tier": BOOSTER_TIER,
            "price_paid": 0, "item_name": item_name}


# ── Cosmetic roles (representation only, never the source of truth) ──────

async def get_prestige_roles(guild_id: int) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT id, tier, role_id FROM prestige_roles
            WHERE guild_id = ? ORDER BY tier ASC
            """,
            (guild_id,),
        )
        rows = await cursor.fetchall()
    return [{"id": r[0], "tier": r[1], "role_id": r[2]} for r in rows]


# ── Prestige inventory equip (per-tier, multi-equip, no stacking) ───────

async def equip_prestige(bot, guild, member, tier: int) -> dict:
    """Manual equip of one owned prestige tier. Independent per-tier, no stacking of multipliers.

    Returns {success, error, already}.
    Uses slot_lock, check_bot_role_position, role_removal_blocked, live verification,
    grant-only-selected-tier, failure preservation, idempotent concurrent clicks.
    Does not auto-equip on purchase/startup/rejoin; caller is /inventory.
    """
    try:
        tier = int(tier)
    except Exception:
        return {"success": False, "error": "Invalid tier."}
    if tier not in TIERS:
        return {"success": False, "error": "Invalid tier."}
    if bot is None or guild is None or member is None:
        return {"success": False, "error": "Missing context."}
    from utils.equip_engine import slot_lock
    from utils.permissions import check_bot_role_position
    from utils.timed_ownership import is_ambiguous_discord_role_error
    guild_id = int(guild.id)
    user_id = int(member.id)
    async with slot_lock(guild_id, user_id):
        rows = await _prestige_rows_for_user(guild_id, user_id)
        found = _find_prestige_entry(rows, tier)
        if not found:
            return {"success": False, "error": f"You don't own Prestige {tier_label(tier)}."}
        rid, iname, meta = found
        if bool(meta.get("equipped")):
            # Already equipped — verify role actually present, if missing try to re-grant? Spec says no auto, but idempotent success if flag true.
            # We treat as success without extra Discord call, but ensure flag true stays.
            return {"success": True, "already": True}
        # Eligibility: I-V need permanent >= tier; VI needs effective VI
        if 1 <= tier <= MAX_PERMANENT_TIER:
            try:
                perm = await get_permanent_prestige(guild_id, user_id)
            except Exception:
                perm = 0
            if tier > int(perm):
                return {"success": False, "error": f"You haven't unlocked Prestige {tier_label(tier)} yet."}
        else:  # VI
            # Must be booster and have VI activation active in current session
            try:
                eff = await get_effective_prestige(guild_id, user_id, member=member)
            except Exception:
                eff = 0
            if int(eff) != BOOSTER_TIER:
                return {"success": False, "error": "Prestige VI is only available while boosting and activated."}
        roles = await get_prestige_roles(guild_id)
        role_by_tier = {int(r["tier"]): int(r["role_id"]) for r in roles}
        role_id = role_by_tier.get(tier)
        if not role_id:
            return {"success": False, "error": "No role is configured for this Prestige tier."}
        # Resolve role object
        try:
            role_obj = guild.get_role(int(role_id))
        except Exception:
            role_obj = None
        if role_obj is None:
            return {"success": False, "error": "Configured Prestige role not found in this server (deleted or wrong id)."}
        can_assign, warning = check_bot_role_position(guild, role_obj)
        if not can_assign:
            return {"success": False, "error": warning}
        # Idempotent: if already has role, just flip flag
        if role_obj in (getattr(member, "roles", None) or ()):
            meta["prestige_tier"] = tier
            meta["equipped"] = True
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("UPDATE inventory_items SET metadata=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(meta), rid))
                await db.commit()
            return {"success": True, "already": True}
        # Grant only selected tier — never touches other prestige roles
        # Live verification via fetch if cached shows absent
        # _role_presence_for_add logic inlined: confirm absence via fetch_member
        present_before_add = role_obj in (getattr(member, "roles", None) or ())
        if not present_before_add and hasattr(guild, "fetch_member"):
            try:
                fresh = await guild.fetch_member(user_id)
                if fresh is not None:
                    if role_obj in (getattr(fresh, "roles", None) or ()):
                        present_before_add = True
                    # update member reference to fresh for post-add check
                    member = fresh
            except Exception as e:
                # Fetch failure is not evidence — fail closed, don't grant on unverified absence
                if isinstance(e, Exception) and "NotFound" in type(e).__name__:
                    return {"success": False, "error": "Member not found in guild."}
                return {"success": False, "error": "Could not confirm your current roles with Discord. Nothing was changed — please try again."}
        if present_before_add:
            meta["prestige_tier"] = tier
            meta["equipped"] = True
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("UPDATE inventory_items SET metadata=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(meta), rid))
                await db.commit()
            return {"success": True, "already": True}
        try:
            await member.add_roles(role_obj, reason=f"Prestige {tier_label(tier)} equipped")
        except Exception as e:
            ambiguous = is_ambiguous_discord_role_error(e, member=member, role=role_obj)
            # Live verification: did role appear despite exception?
            try:
                role_now_present = role_obj in (getattr(member, "roles", None) or ())
                if not role_now_present and hasattr(guild, "fetch_member"):
                    try:
                        fresh2 = await guild.fetch_member(user_id)
                        if fresh2 is not None:
                            role_now_present = role_obj in (getattr(fresh2, "roles", None) or ())
                            if role_now_present:
                                member = fresh2
                    except Exception:
                        pass
            except Exception:
                role_now_present = False
            if role_now_present:
                meta["prestige_tier"] = tier
                meta["equipped"] = True
                async with aiosqlite.connect(DB_PATH) as db:
                    await db.execute("UPDATE inventory_items SET metadata=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(meta), rid))
                    await db.commit()
                return {"success": True}
            if ambiguous:
                return {"success": False, "error": str(e), "uncertain": True}
            return {"success": False, "error": str(e)}
        # Verify present after grant
        try:
            role_now_present = role_obj in (getattr(member, "roles", None) or ())
            if not role_now_present and hasattr(guild, "fetch_member"):
                try:
                    fresh3 = await guild.fetch_member(user_id)
                    if fresh3 is not None:
                        role_now_present = role_obj in (getattr(fresh3, "roles", None) or ())
                except Exception:
                    pass
        except Exception:
            role_now_present = False
        if not role_now_present:
            return {"success": False, "error": "Could not verify role was added. Please try again.", "uncertain": True}
        # Persist equipped flag only after confirmed grant
        meta["prestige_tier"] = tier
        meta["equipped"] = True
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE inventory_items SET metadata=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(meta), rid))
            await db.commit()
        return {"success": True}


async def unequip_prestige(bot, guild, member, tier: int) -> dict:
    """Manual unequip of one prestige tier. Only removes that tier's role, preserves ownership."""
    try:
        tier = int(tier)
    except Exception:
        return {"success": False, "error": "Invalid tier."}
    if tier not in TIERS:
        return {"success": False, "error": "Invalid tier."}
    if bot is None or guild is None or member is None:
        return {"success": False, "error": "Missing context."}
    from utils.equip_engine import slot_lock
    from utils.timed_ownership import role_removal_blocked
    guild_id = int(guild.id)
    user_id = int(member.id)
    async with slot_lock(guild_id, user_id):
        rows = await _prestige_rows_for_user(guild_id, user_id)
        found = _find_prestige_entry(rows, tier)
        if not found:
            return {"success": False, "error": f"You don't own Prestige {tier_label(tier)}."}
        rid, iname, meta = found
        if not bool(meta.get("equipped")):
            # Already unequipped — verify role absent? If role still present but flag false, we should still try to remove? But spec says flag is source for equip, not role. Unequip when already false should be idempotent success.
            # Check if role still present unexpectedly, then attempt removal? We'll treat as success but ensure flag false.
            # Ensure DB flag is false
            if bool(meta.get("equipped")) is False:
                return {"success": True, "already": True}
        # Resolve role
        roles = await get_prestige_roles(guild_id)
        role_by_tier = {int(r["tier"]): int(r["role_id"]) for r in roles}
        role_id = role_by_tier.get(tier)
        # If no role configured, just clear flag (ownership preserved, nothing to remove)
        if not role_id:
            meta["prestige_tier"] = tier
            meta["equipped"] = False
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("UPDATE inventory_items SET metadata=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(meta), rid))
                await db.commit()
            return {"success": True}
        try:
            role_obj = guild.get_role(int(role_id))
        except Exception:
            role_obj = None
        if role_obj is None:
            # Missing Discord role never deletes ownership — just clear flag
            meta["prestige_tier"] = tier
            meta["equipped"] = False
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("UPDATE inventory_items SET metadata=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(meta), rid))
                await db.commit()
            return {"success": True}
        # Live fetch verification for presence
        fetch = getattr(guild, "fetch_member", None)
        verified_member = None
        if callable(fetch):
            try:
                verified_member = await fetch(user_id)
            except Exception as e:
                # If fetch fails, fail closed — don't falsely report unequipped
                return {"success": False, "error": f"Could not verify your current roles with Discord: {e}"}
        live_member = verified_member if verified_member is not None else member
        role_present = role_obj in (getattr(live_member, "roles", None) or ())
        if not role_present:
            # Already not wearing — clear flag
            meta["prestige_tier"] = tier
            meta["equipped"] = False
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("UPDATE inventory_items SET metadata=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(meta), rid))
                await db.commit()
            return {"success": True, "already": True}
        # Check if other entitlement keeps role (preserve other-system roles)
        kept = await role_removal_blocked(guild_id, user_id, int(role_id), retiring=f"prestige:{tier}", bot=bot, member=live_member)
        if kept:
            # Role is kept due to other entitlement — but we still clear equipped flag (unequipped) without removing role
            meta["prestige_tier"] = tier
            meta["equipped"] = False
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("UPDATE inventory_items SET metadata=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(meta), rid))
                await db.commit()
            return {"success": True, "kept_reason": kept}
        # Attempt removal
        actor = live_member if callable(getattr(live_member, "remove_roles", None)) else member
        try:
            await actor.remove_roles(role_obj, reason=f"Prestige {tier_label(tier)} unequipped")
        except Exception as e:
            # On failure, do NOT set equipped false — report error, preserve equipped true
            # Check if role still present via fresh fetch
            try:
                still_present = role_obj in (getattr(actor, "roles", None) or ())
                if callable(fetch):
                    try:
                        fresh2 = await fetch(user_id)
                        if fresh2 is not None:
                            still_present = role_obj in (getattr(fresh2, "roles", None) or ())
                    except Exception:
                        pass
            except Exception:
                still_present = True
            if not still_present:
                # Role actually gone despite exception — treat as success and clear flag
                meta["prestige_tier"] = tier
                meta["equipped"] = False
                async with aiosqlite.connect(DB_PATH) as db:
                    await db.execute("UPDATE inventory_items SET metadata=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(meta), rid))
                    await db.commit()
                return {"success": True}
            return {"success": False, "error": str(e)}
        # Verify absent after removal
        try:
            if callable(fetch):
                try:
                    fresh3 = await fetch(user_id)
                    if fresh3 is not None:
                        still_present2 = role_obj in (getattr(fresh3, "roles", None) or ())
                    else:
                        still_present2 = role_obj in (getattr(actor, "roles", None) or ())
                except Exception:
                    still_present2 = role_obj in (getattr(actor, "roles", None) or ())
            else:
                still_present2 = role_obj in (getattr(actor, "roles", None) or ())
        except Exception:
            still_present2 = False
        if still_present2:
            # Failed to remove but flag should stay true — not falsely unequipped
            return {"success": False, "error": "Could not verify role was removed. Please try again."}
        # Success — clear flag but preserve ownership
        meta["prestige_tier"] = tier
        meta["equipped"] = False
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE inventory_items SET metadata=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(meta), rid))
            await db.commit()
        return {"success": True}


async def handle_vi_full_unboost(bot, guild, member) -> dict:
    """Confirmed full unboost (premium_since is None) removes VI ownership+activation+role.

    Preserves other-system roles via role_removal_blocked. Partial reduction (level 2->1) is no-op.
    Reboost never auto-recreates. Live verification via fetch_member.
    Returns {removed, error}.
    """
    if guild is None or member is None:
        return {"removed": False, "error": "missing context"}
    guild_id = int(guild.id)
    user_id = int(member.id)
    # Live check: if member is still boosting, this is not full unboost — no trigger
    # Must fetch fresh to avoid stale cache where premium_since still truthy but boost dropped
    live_premium = getattr(member, "premium_since", None)
    # Try live fetch for authoritative check
    if hasattr(guild, "fetch_member"):
        try:
            fresh = await guild.fetch_member(user_id)
            if fresh is not None:
                live_premium = getattr(fresh, "premium_since", None)
                member = fresh
        except Exception:
            pass
    if live_premium is not None:
        return {"removed": False, "error": None}  # partial or still boosting — no trigger
    from utils.equip_engine import slot_lock
    from utils.timed_ownership import role_removal_blocked
    from utils.permissions import check_bot_role_position
    async with slot_lock(guild_id, user_id):
        # Delete activation (confirmed)
        async with aiosqlite.connect(DB_PATH) as db:
            # Check if activation exists
            row = await (await db.execute("SELECT activated_at FROM prestige_vi_activations WHERE guild_id=? AND user_id=?", (guild_id, user_id))).fetchone()
            # Delete ownership inventory row for VI
            rows = await (await db.execute("SELECT id, metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type=?", (guild_id, user_id, PRESTIGE_ITEM_TYPE))).fetchall()
            vi_ids = []
            for rid, meta_raw in rows:
                try:
                    meta = json.loads(meta_raw) if meta_raw else {}
                    if int(meta.get("prestige_tier", 0)) == BOOSTER_TIER:
                        vi_ids.append(rid)
                except Exception:
                    continue
            has_vi_ownership = bool(vi_ids)
            has_vi_activation = row is not None
            if not has_vi_ownership and not has_vi_activation:
                return {"removed": False, "error": None}
            # Determine role to remove if present
            roles = await get_prestige_roles(guild_id)
            role_id = next((r["role_id"] for r in roles if int(r["tier"]) == BOOSTER_TIER), None)
            role_obj = guild.get_role(int(role_id)) if role_id else None
            # Check entitlement before removing (preserve other-system roles)
            should_remove_role = False
            if role_obj is not None:
                # Fetch verified member for presence check
                fetch = getattr(guild, "fetch_member", None)
                verified = None
                if callable(fetch):
                    try:
                        verified = await fetch(user_id)
                    except Exception:
                        verified = None
                live_member = verified if verified is not None else member
                if role_obj in (getattr(live_member, "roles", None) or ()):
                    # Is role still entitled via other non-prestige entitlement? role_removal_blocked checks other systems
                    kept = await role_removal_blocked(guild_id, user_id, int(role_id), retiring="prestige:6", bot=bot, member=live_member)
                    if not kept:
                        should_remove_role = True
                    else:
                        should_remove_role = False
                # else not present — still delete DB but no Discord call
            # Now perform DB deletions in same transaction
            await db.execute("BEGIN IMMEDIATE")
            try:
                if has_vi_activation:
                    await db.execute("DELETE FROM prestige_vi_activations WHERE guild_id=? AND user_id=?", (guild_id, user_id))
                for rid in vi_ids:
                    await db.execute("DELETE FROM inventory_items WHERE id=? AND guild_id=? AND user_id=?", (rid, guild_id, user_id))
                await db.commit()
            except Exception as e:
                await db.execute("ROLLBACK")
                return {"removed": False, "error": str(e)}
        # Outside DB tx, attempt role removal if needed
        if should_remove_role and role_obj is not None:
            try:
                # Re-resolve live member for removal actor
                fetch = getattr(guild, "fetch_member", None)
                verified2 = None
                if callable(fetch):
                    try:
                        verified2 = await fetch(user_id)
                    except Exception:
                        verified2 = None
                actor = verified2 if verified2 is not None and callable(getattr(verified2, "remove_roles", None)) else member
                # Hierarchy check already implied? check again
                can_rem, warn = check_bot_role_position(guild, role_obj)
                if can_rem:
                    await actor.remove_roles(role_obj, reason="Prestige VI expired — boost ended")
                else:
                    print(f"[PRESTIGE VI] Hierarchy blocks removal: {warn}")
            except Exception as e:
                print(f"[PRESTIGE VI] Failed to remove VI role on unboost: {e}")
                # DB already deleted, role removal failure is non-fatal — log and return partial
                return {"removed": True, "role_error": str(e)}
        return {"removed": True}


async def sync_prestige_roles(bot, guild, member, effective_tier=None) -> dict:
    """
    Cosmetic only. Ensures the member wears exactly the configured role for
    their effective Prestige tier and no other configured prestige role.
    Never grants Prestige state or multipliers — those derive from the DB +
    Discord booster status (see get_effective_prestige).

    Grant-first order (validate → grant → remove) with fail-closed semantics:
    - Desired mapping/existence/hierarchy is validated before any mutation.
    - Desired role is granted first; only after success are outdated roles removed.
    - On definitive grant failure (4xx/Forbidden/NotFound) outdated roles are preserved.
    - On ambiguous failure (timeout/5xx/429/network or role already present) also preserved,
      caller can retry; next sync verifies `role in member.roles`.
    - Failed removals are reported as `stale_roles` and keep desired, allowing retry.
    Returns {success, error, desired_role_id, preserved, stale_roles} for callers;
    existing callers that ignore the return remain safe.
    """
    if bot is None or guild is None or member is None:
        print(f"[PRESTIGE ROLE WARNING] role sync skipped, missing context "
              f"(bot={bot is not None} guild={guild is not None} "
              f"member={member is not None})")
        return {"success": False, "error": "missing context", "desired_role_id": None, "preserved": True, "stale_roles": []}
    from utils.equip_engine import slot_lock
    async with slot_lock(guild.id, member.id):
        if effective_tier is None:
            effective_tier = await get_effective_prestige(
                guild.id, member.id, member=member)

        # Inventory-mode detection: if any prestige inventory row exists, this guild/user
        # is on the new per-tier manual equip model (no auto-grant). Sync becomes
        # VI-cleanup only: if VI inventory remains but effective !=6, it is stale (activation
        # reconciled away) — remove VI inventory + VI role if not otherwise entitled.
        # I–V are never auto-granted/removed here; equip/unequip via /inventory is the only path.
        try:
            prestige_rows = await _prestige_rows_for_user(guild.id, member.id)
        except Exception:
            prestige_rows = []
        if prestige_rows:
            # Check for stale VI ownership when VI not effective
            vi_entries = [r for r in prestige_rows if _parse_prestige_meta(r[2]).get("prestige_tier") == BOOSTER_TIER and int(r[3] or 0) > 0]
            if vi_entries and int(effective_tier) != BOOSTER_TIER:
                # Determine if this is a confirmed full unboost or just activation loss
                # Compare live premium_since via fetch if possible
                live_premium = getattr(member, "premium_since", None)
                if hasattr(guild, "fetch_member"):
                    try:
                        _fresh = await guild.fetch_member(member.id)
                        if _fresh is not None:
                            live_premium = getattr(_fresh, "premium_since", None)
                            member = _fresh
                    except Exception:
                        pass
                # Only delete inventory if VI not effective (activation gone) — for inventory mode we treat any non-VI effective as stale
                # But preserve if still boosting? get_effective already reconciled activation based on session; if still boosting but no activation, VI should not be owned.
                # Remove VI inventory rows
                for rid, _, _, _ in vi_entries:
                    try:
                        async with aiosqlite.connect(DB_PATH) as _db:
                            await _db.execute("DELETE FROM inventory_items WHERE id=? AND guild_id=? AND user_id=?", (rid, guild.id, member.id))
                            await _db.commit()
                    except Exception as _e:
                        print(f"[PRESTIGE] Failed to clean stale VI inventory for {member.id}: {_e}")
                # Also try to remove VI role if present and not otherwise entitled
                try:
                    roles_cfg = await get_prestige_roles(guild.id)
                    vi_role_id = next((r["role_id"] for r in roles_cfg if int(r["tier"]) == BOOSTER_TIER), None)
                    if vi_role_id:
                        from utils.timed_ownership import role_removal_blocked
                        role_obj = guild.get_role(int(vi_role_id))
                        if role_obj is not None and role_obj in (getattr(member, "roles", None) or ()):
                            kept = await role_removal_blocked(guild.id, member.id, int(vi_role_id), retiring="prestige:6", bot=bot, member=member)
                            if not kept:
                                try:
                                    await member.remove_roles(role_obj, reason="Prestige VI expired")
                                except Exception as _re:
                                    print(f"[PRESTIGE] Failed to remove stale VI role: {_re}")
                except Exception as _e2:
                    print(f"[PRESTIGE] VI stale role cleanup failed: {_e2}")
                # Activation table also cleaned via get_effective's reconcile, but ensure deleted
                try:
                    async with aiosqlite.connect(DB_PATH) as _db2:
                        await _db2.execute("DELETE FROM prestige_vi_activations WHERE guild_id=? AND user_id=?", (guild.id, member.id))
                        await _db2.commit()
                except Exception:
                    pass
                return {"success": True, "error": None, "desired_role_id": None, "preserved": True, "stale_roles": []}
            # No stale VI, no auto-grant for I–V in inventory mode — cosmetic-only
            return {"success": True, "error": None, "desired_role_id": None, "preserved": True, "stale_roles": []}

        roles = await get_prestige_roles(guild.id)
        role_by_tier = {r["tier"]: r["role_id"] for r in roles}
        desired_role_id = role_by_tier.get(int(effective_tier))
        ctx = f"guild={guild.id} user={member.id} tier={tier_label(effective_tier)}"

        from utils.permissions import check_bot_role_position
        from utils.timed_ownership import role_removal_blocked, is_ambiguous_discord_role_error

        # Collect current valid prestige roles the member actually wears
        current_valid = {}
        for tier, role_id in role_by_tier.items():
            try:
                role_obj = guild.get_role(int(role_id))
            except Exception:
                role_obj = None
            if role_obj is not None and role_obj in (getattr(member, "roles", None) or ()):
                current_valid[int(tier)] = role_obj

        # Validate desired mapping/existence/hierarchy before any mutation
        desired_role = None
        if desired_role_id is not None:
            try:
                desired_role = guild.get_role(int(desired_role_id))
            except Exception:
                desired_role = None
            if desired_role is None:
                print(f"[PRESTIGE ROLE WARNING] {ctx}: configured role id "
                      f"{desired_role_id} was not found in this server (deleted or "
                      f"wrong id). Re-select it under the Prestige roles settings.")
                # No desired to grant — preserve outdated, report stale as-is
                return {"success": False, "error": "was not found in this server", "desired_role_id": int(desired_role_id) if str(desired_role_id).isdigit() else desired_role_id, "preserved": True, "stale_roles": []}
            # Hierarchy check before mutation
            can_assign, warning = check_bot_role_position(guild, desired_role)
            if not can_assign:
                print(f"[PRESTIGE ROLE WARNING] {ctx} role={desired_role.id}: {warning}")
                return {"success": False, "error": warning, "desired_role_id": int(desired_role_id), "preserved": True, "stale_roles": []}
            # Already has desired — skip grant, proceed to removal
            if desired_role in (getattr(member, "roles", None) or ()):
                desired_role = None  # mark as already present, no grant needed
        else:
            if int(effective_tier) > 0:
                print(f"[PRESTIGE ROLE WARNING] {ctx}: no role is configured for "
                      f"this tier (configured tiers: "
                      f"{', '.join(tier_label(t) for t in sorted(role_by_tier)) or 'none'}). "
                      f"Set it under the Prestige roles settings.")
            # No desired role configured — do not grant, but still clean outdated below?
            # For missing mapping we preserve and do not remove (fail-closed)
            if not desired_role_id and int(effective_tier) > 0:
                return {"success": False, "error": "no role is configured for this tier", "desired_role_id": None, "preserved": True, "stale_roles": []}

        # Grant desired first (if needed)
        if desired_role is not None:
            # Check again role still not present (race)
            if desired_role not in (getattr(member, "roles", None) or ()):
                try:
                    await member.add_roles(desired_role, reason="Prestige tier")
                except Exception as e:
                    # Ambiguous vs definitive
                    ambiguous = is_ambiguous_discord_role_error(e, member=member, role=desired_role)
                    # If role appeared despite exception, treat as success
                    try:
                        role_now_present = desired_role in (getattr(member, "roles", None) or ())
                    except Exception:
                        role_now_present = False
                    if role_now_present:
                        print(f"[PRESTIGE] add_roles raised but role {desired_role.id} now present, treating as success: {e}")
                    elif ambiguous:
                        print(f"[PRESTIGE] Failed to add tier role: {type(e).__name__}: {e} ({ctx} role={desired_role.id})")
                        return {"success": False, "error": str(e), "desired_role_id": int(desired_role_id), "preserved": True, "stale_roles": []}
                    else:
                        print(f"[PRESTIGE] Failed to add tier role: {type(e).__name__}: {e} ({ctx} role={desired_role.id})")
                        return {"success": False, "error": str(e), "desired_role_id": int(desired_role_id), "preserved": True, "stale_roles": []}
            # After grant, update current_valid to include desired for removal logic
            # (so we don't try to remove it)
        
        # Remove outdated roles only after successful grant (or already had desired)
        # Coexistence: I–V (tiers 1-5) are kept when tier <= permanent; only higher
        # unearned tiers and VI when not effective are removed. This preserves
        # lower prestige history while still cleaning stale higher/VI roles.
        # Fetch permanent for correct I-V keep decision (VI effective is 6 but
        # permanent may be 0..5).
        try:
            permanent_tier = await get_permanent_prestige(guild.id, member.id)
        except Exception:
            permanent_tier = int(effective_tier) if int(effective_tier) <= 5 else 0
        stale_roles = []
        for tier, role_id in role_by_tier.items():
            tier_int = int(tier)
            role_obj = guild.get_role(int(role_id))
            if role_obj is None or role_obj not in (getattr(member, "roles", None) or ()):
                continue
            # Decide if this role should be kept (coexistence)
            should_keep = False
            if 1 <= tier_int <= 5:
                # Keep earned I-V roles (tier <= permanent) — lower tiers coexist
                if tier_int <= int(permanent_tier):
                    should_keep = True
                # Also keep the effective I-V role itself (when effective 1-5,
                # permanent==effective, already covered; when effective 6, the
                # permanent path above covers it)
                elif tier_int == int(effective_tier):
                    should_keep = True
            elif tier_int == 6:
                if int(effective_tier) == 6:
                    should_keep = True
            else:
                # Unknown tier — keep fail-closed
                should_keep = True
            if should_keep:
                continue
            # Check protected/fail-closed
            kept = await role_removal_blocked(guild.id, member.id, int(role_id),
                                              retiring=f"prestige:{tier}", bot=bot, member=member)
            if kept:
                print(f"[PRESTIGE] Keeping tier {tier} role {role_id}: {kept}")
                stale_roles.append(int(role_id))
                continue
            try:
                await member.remove_roles(role_obj, reason="Prestige tier changed")
            except Exception as e:
                print(f"[PRESTIGE] Failed to remove tier {tier} role: {e}")
                stale_roles.append(int(role_id))

        if stale_roles:
            # Any stale requires retry — success is False regardless of grant path
            print(f"[PRESTIGE] stale prestige roles remain: {stale_roles} ({ctx})")
            return {"success": False, "error": f"stale prestige roles remain: {stale_roles}", "desired_role_id": int(desired_role_id) if desired_role_id is not None else None, "preserved": True, "stale_roles": stale_roles}

        return {"success": True, "error": None, "desired_role_id": int(desired_role_id) if desired_role_id is not None else None, "preserved": True, "stale_roles": []}
