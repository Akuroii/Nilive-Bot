import os
import json
import csv
import io
import datetime
import requests as _req
import aiosqlite
from flask import jsonify, request, session, abort, Response, current_app
from markupsafe import escape as _esc
from database import DB_PATH
from dashboard.utils.async_utils import run_async
from dashboard.auth import login_required, current_user_id, current_user
from dashboard.permissions import (
    get_session_guild_id, log_action, require_api_permission,
    LEVEL_OWNER, LEVEL_ADMIN, LEVEL_MODERATOR,
)
from dashboard.api import api_bp

# ── Leveling ──────────────────────────────────────────────────────────────────

@api_bp.route("/leveling/leaderboard")
@require_api_permission(LEVEL_ADMIN)
def leveling_leaderboard_partial():
    guild_id = get_session_guild_id()

    # Finalized Prestige: legacy levels.prestige above the permanent max is
    # treated as V for ranking/badge display (never rewritten).
    from utils.prestige import MAX_PERMANENT_TIER

    async def fetch():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT user_id, xp, level, prestige FROM levels
                WHERE guild_id = ?
                ORDER BY MIN(prestige, ?) DESC, xp DESC LIMIT 50
            """, (guild_id, MAX_PERMANENT_TIER))
            return await cursor.fetchall()

    rows = run_async(fetch())

    async def resolve():
        from utils.discord_user_cache import resolve_users
        return await resolve_users(guild_id, [r[0] for r in rows])

    user_map = run_async(resolve()) if rows else {}

    from dashboard.utils.user_identity import render_user_identity_html
    html = ""
    for i, r in enumerate(rows, 1):
        prestige = min(r[3] or 0, MAX_PERMANENT_TIER)
        badge = f"<span class='badge badge-accent'>★{prestige}</span>" if prestige else ""
        u = user_map.get(r[0], {})
        identity_html = render_user_identity_html(
            r[0], u.get("display_name"), u.get("username"), u.get("avatar_url"))
        html += (
            f"<tr><td>#{i}</td>"
            f"<td><div style='display:flex;align-items:center;gap:8px;'>{badge}{identity_html}</div></td>"
            f"<td><span class='badge badge-accent'>Lv {r[2]}</span></td>"
            f"<td>{r[1]:,} XP</td></tr>"
        )
    return html or "<tr><td colspan='4' class='empty'>No data yet</td></tr>"


@api_bp.route("/leveling/config", methods=["GET"])
@require_api_permission(LEVEL_ADMIN)
def get_leveling_config_api():
    guild_id = get_session_guild_id()

    async def fetch():
        # The same effective-config helper the runtime calls, so the page shows
        # exactly what the bot enforces for this guild (defaults included) —
        # never a blank row that the UI renders as OFF.
        from utils.xp_calculator import get_leveling_config
        return await get_leveling_config(guild_id)

    cfg = dict(run_async(fetch()) or {})
    if cfg.get("guild_id") is not None:
        cfg["guild_id"] = str(cfg["guild_id"])
    if cfg.get("levelup_channel_id") is not None:
        cfg["levelup_channel_id"] = str(cfg["levelup_channel_id"])
    return jsonify({"config": cfg})


# Whole-number Leveling settings the save handler writes, with the range each
# one may hold. The form's numeric inputs arrive as strings — and as '' when an
# admin clears one — and the old code ran int() straight over them, so a blank
# or "30.5" raised ValueError, Flask answered with an HTML 500, the dashboard's
# res.json() threw while parsing it and the page reported "Connection error"
# with nothing written. Bounds mirror the form's own min/max (with headroom so
# an existing stored value is never rejected): they only turn away numbers the
# engine cannot mean, e.g. negative XP or a zero-width spam threshold.
_LEVELING_INT_FIELDS = (
    # field,                        label,                     default,  min,  max
    ("message_xp_enabled",          "Message XP enabled",            1,    0,     1),
    ("xp_per_word",                 "XP per word",                   1,    0,   100),
    ("xp_min_per_message",          "Min XP per message",            5,    0, 100000),
    ("xp_max_per_message",          "Max XP per message",           50,    0, 100000),
    ("xp_cooldown_seconds",         "Cooldown (seconds)",           10,    0, 86400),
    ("voice_xp_enabled",            "Voice XP enabled",              1,    0,     1),
    ("voice_xp_per_minute",         "XP per minute in voice",        3,    0, 10000),
    ("voice_require_unmuted",       "Require unmuted to earn voice XP", 1, 0,     1),
    # ON (default) = no Voice XP while alone, deafened or in the AFK channel.
    # Separate from voice_require_unmuted, which only governs mute.
    ("voice_farming_guard",         "Voice XP anti-farming guard",   1,    0,     1),
    ("spam_detection_enabled",      "Enable spam detection",         1,    0,     1),
    ("spam_threshold",              "Spam threshold (messages)",    10,    2, 10000),
    ("spam_window_seconds",         "Spam window (seconds)",        20,    1,  3600),
    ("spam_xp_penalty_divisor",     "XP penalty divisor (1/N)",   1000,  100, 1000000),
    ("levelup_announce",            "Announce level ups",            1,    0,     1),
    # OFF (0, the default) = Level reward roles accumulate as they always did.
    # ON (1) = the progression is exclusive: delivering a higher Level reward
    # role removes the superseded lower ones (utils/level_claims.py's
    # superseded_role_ids/enforce_role_progression). The column has always
    # existed; this is its read/write surface, not a new setting.
    ("remove_old_reward_role",      "Remove old reward role when new one is given", 0, 0, 1),
)


def _leveling_config_ints(data):
    """Validate the whole-number settings before anything is written.

    Returns (values, error): `values` maps field -> int, or `error` is the
    message to hand back to the dashboard. A key that is absent keeps its
    default (partial payloads stay valid); a key that is present but blank,
    fractional or out of range is named in the error."""
    values = {}
    for field, label, default, lo, hi in _LEVELING_INT_FIELDS:
        raw = data.get(field, default)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None, f"{label} is required"
        if isinstance(raw, float) and not raw.is_integer():
            return None, f"{label} must be a whole number"
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None, f"{label} must be a whole number"
        if not lo <= value <= hi:
            return None, f"{label} must be between {lo} and {hi}"
        values[field] = value
    # A minimum above the maximum silently pays the minimum on every message
    # (calculate_message_xp clamps to max(min, min(max, base))).
    if values["xp_min_per_message"] > values["xp_max_per_message"]:
        return None, "Min XP per message cannot be greater than Max XP per message"
    return values, None


@api_bp.route("/leveling/config", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def save_leveling_config_api():
    guild_id = get_session_guild_id()
    # silent=True: a body that is not JSON must not turn into Flask's HTML 400
    # that the dashboard can only report as a connection error.
    data = request.get_json(silent=True)
    if data is None:
        # An empty body means "everything at its default". A body we cannot
        # parse is an error worth showing, not a silent reset to defaults.
        if request.get_data(cache=True).strip():
            return jsonify({"success": False, "error": "Request body is not valid JSON"}), 400
        data = {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "Expected a JSON object"}), 400

    values, error = _leveling_config_ints(data)
    if error:
        return jsonify({"success": False, "error": error}), 400

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO leveling_config
                    (guild_id, message_xp_enabled, xp_per_word,
                     xp_min_per_message, xp_max_per_message,
                     xp_cooldown_seconds, voice_xp_enabled,
                     voice_xp_per_minute, voice_require_unmuted,
                     voice_farming_guard,
                     spam_detection_enabled, spam_threshold,
                     spam_window_seconds, spam_xp_penalty_divisor, levelup_announce,
                     levelup_channel_id, levelup_message,
                     remove_old_reward_role)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    message_xp_enabled      = excluded.message_xp_enabled,
                    xp_per_word            = excluded.xp_per_word,
                    xp_min_per_message     = excluded.xp_min_per_message,
                    xp_max_per_message     = excluded.xp_max_per_message,
                    xp_cooldown_seconds    = excluded.xp_cooldown_seconds,
                    voice_xp_enabled       = excluded.voice_xp_enabled,
                    voice_xp_per_minute    = excluded.voice_xp_per_minute,
                    voice_require_unmuted  = excluded.voice_require_unmuted,
                    voice_farming_guard    = excluded.voice_farming_guard,
                    spam_detection_enabled = excluded.spam_detection_enabled,
                    spam_threshold         = excluded.spam_threshold,
                    spam_window_seconds    = excluded.spam_window_seconds,
                    spam_xp_penalty_divisor = excluded.spam_xp_penalty_divisor,
                    levelup_announce       = excluded.levelup_announce,
                    levelup_channel_id     = excluded.levelup_channel_id,
                    levelup_message        = excluded.levelup_message,
                    remove_old_reward_role = excluded.remove_old_reward_role,
                    updated_at             = CURRENT_TIMESTAMP
            """, (
                guild_id,
                values["message_xp_enabled"],
                values["xp_per_word"],
                values["xp_min_per_message"],
                values["xp_max_per_message"],
                values["xp_cooldown_seconds"],
                values["voice_xp_enabled"],
                values["voice_xp_per_minute"],
                values["voice_require_unmuted"],
                values["voice_farming_guard"],
                values["spam_detection_enabled"],
                values["spam_threshold"],
                values["spam_window_seconds"],
                values["spam_xp_penalty_divisor"],
                values["levelup_announce"],
                data.get("levelup_channel_id") or None,
                data.get("levelup_message") or None,
                values["remove_old_reward_role"],
            ))
            await db.commit()

    try:
        run_async(save())
    except Exception as exc:
        # Nothing was stored, so this is the one failure the caller must hear
        # about — as JSON, not as Flask's HTML 500.
        current_app.logger.exception("leveling config save failed (guild=%s)", guild_id)
        return jsonify({
            "success": False,
            "error": f"Could not save leveling config: {exc}"[:300],
        }), 500

    try:
        log_action(guild_id, "Updated leveling config", "leveling")
    except Exception:
        # The config is committed and already live; a failed audit row is not a
        # failed save, and returning 500 here made the dashboard report an error
        # for a save that had in fact happened.
        current_app.logger.exception(
            "leveling config audit log failed (guild=%s)", guild_id)
    return jsonify({"success": True})


@api_bp.route("/leveling/rewards", methods=["GET"])
@require_api_permission(LEVEL_ADMIN)
def get_leveling_rewards():
    """Role level rewards as JSON, mirroring get_leveling_currency_rewards().

    systems/leveling.html refreshes the role-reward table in place from this
    endpoint on page load and after every add/delete. Without it the refresh
    got a 404 and the page warned that the table could not be refreshed. Same
    columns and ORDER BY as the page route in dashboard/app.py, so the
    client-side re-render matches the server-rendered first paint row for row.
    Read-only: it writes nothing and no entitlement or audience rule changes.
    """
    guild_id = get_session_guild_id()

    async def fetch():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, level, role_id, audience
                FROM leveling_rewards
                WHERE guild_id = ? ORDER BY level ASC
            """, (guild_id,))
            return await cursor.fetchall()

    rows = run_async(fetch())
    # role_id goes out as a string: Discord IDs exceed 2^53, so a JSON number
    # would be rounded by the browser's JSON.parse and the row would show (and
    # look up) the wrong role. str() keeps the stored value exact, including
    # legacy rows that hold something other than a number.
    return jsonify({"rewards": [{
        "id": r[0], "level": r[1],
        "role_id": "" if r[2] is None else str(r[2]),
        "audience": r[3],
    } for r in rows]})


def _reward_audience(data):
    """'everyone' (default) or 'boosters'; anything else is rejected."""
    audience = (data or {}).get("audience") or "everyone"
    return audience if audience in ("everyone", "boosters") else None


@api_bp.route("/leveling/reward", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def add_leveling_reward():
    guild_id = get_session_guild_id()
    data     = request.json or {}
    audience = _reward_audience(data)
    if audience is None:
        return jsonify({"success": False, "error": "Audience must be 'everyone' or 'boosters'"}), 400

    role_id = data.get("role_id")
    if not role_id:
        return jsonify({"success": False, "error": "Role is required"}), 400
    str_role = str(role_id).strip()

    from dashboard.utils.role_validation import validate_assignable_role
    valid, err = validate_assignable_role(guild_id, str_role)
    if not valid:
        return jsonify({"success": False, "error": f"Invalid Reward Role: {err}"}), 400

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await db.execute("""
                    SELECT 1 FROM leveling_blacklist_roles
                    WHERE guild_id = ? AND (role_id = ? OR role_id = ?)
                """, (guild_id, str_role, int(str_role) if str_role.isdigit() else str_role))
                if await cursor.fetchone():
                    await db.execute("ROLLBACK")
                    return {"success": False, "error": "This role is blacklisted from earning XP and cannot be configured as a Level reward."}

                await db.execute("""
                    INSERT INTO leveling_rewards (guild_id, level, role_id, audience)
                    VALUES (?, ?, ?, ?)
                """, (guild_id, int(data.get("level")), str_role, audience))
                await db.commit()
                return {"success": True}
            except Exception:
                await db.execute("ROLLBACK")
                raise

    result = run_async(save())
    if not result.get("success"):
        return jsonify(result), 400
    return jsonify(result)


@api_bp.route("/leveling/reward/<int:reward_id>", methods=["DELETE"])
@require_api_permission(LEVEL_ADMIN)
def delete_leveling_reward(reward_id: int):
    guild_id = get_session_guild_id()

    async def delete():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM leveling_rewards WHERE id=? AND guild_id=?",
                (reward_id, guild_id))
            await db.commit()

    run_async(delete())
    return jsonify({"success": True})


@api_bp.route("/leveling/currency-rewards", methods=["GET"])
@require_api_permission(LEVEL_ADMIN)
def get_leveling_currency_rewards():
    guild_id = get_session_guild_id()

    async def fetch():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, level, currency, amount, audience
                FROM leveling_currency_rewards
                WHERE guild_id = ? ORDER BY level ASC
            """, (guild_id,))
            return await cursor.fetchall()

    rows = run_async(fetch())
    return jsonify({"rewards": [{
        "id": r[0], "level": r[1], "currency": r[2], "amount": r[3],
        "audience": r[4],
    } for r in rows]})


@api_bp.route("/leveling/currency-reward", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def add_leveling_currency_reward():
    guild_id = get_session_guild_id()
    data     = request.json or {}

    try:
        level = int(data.get("level"))
        amount = int(data.get("amount"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Level and amount must be numbers"})
    if level <= 0 or amount <= 0:
        return jsonify({"success": False, "error": "Level and amount must be positive"})

    currency = data.get("currency", "balance")
    if currency not in ("balance", "diamonds"):
        return jsonify({"success": False, "error": "Currency must be 'balance' or 'diamonds'"})
    audience = _reward_audience(data)
    if audience is None:
        return jsonify({"success": False, "error": "Audience must be 'everyone' or 'boosters'"})

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO leveling_currency_rewards
                    (guild_id, level, currency, amount, audience)
                VALUES (?, ?, ?, ?, ?)
            """, (guild_id, level, currency, amount, audience))
            await db.commit()

    run_async(save())
    log_action(guild_id,
               f"Added level {level} currency reward: {amount} {currency}",
               "leveling")
    return jsonify({"success": True})


@api_bp.route("/leveling/currency-reward/<int:reward_id>", methods=["DELETE"])
@require_api_permission(LEVEL_ADMIN)
def delete_leveling_currency_reward(reward_id: int):
    guild_id = get_session_guild_id()

    async def delete():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM leveling_currency_rewards WHERE id=? AND guild_id=?",
                (reward_id, guild_id))
            await db.commit()

    run_async(delete())
    return jsonify({"success": True})


@api_bp.route("/leveling/boost-rewards", methods=["GET"])
@require_api_permission(LEVEL_ADMIN)
def get_leveling_boost_rewards():
    guild_id = get_session_guild_id()

    async def fetch():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, level, multiplier, duration_hours
                FROM leveling_boost_rewards
                WHERE guild_id = ? ORDER BY level ASC
            """, (guild_id,))
            return await cursor.fetchall()

    rows = run_async(fetch())
    return jsonify({"rewards": [{
        "id": r[0], "level": r[1], "multiplier": r[2], "duration_hours": r[3],
    } for r in rows]})


@api_bp.route("/leveling/boost-reward", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def add_leveling_boost_reward():
    guild_id = get_session_guild_id()
    data = request.json or {}
    try:
        level = int(data.get("level"))
        duration_hours = int(data.get("duration_hours"))
        multiplier = float(data.get("multiplier"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Level, multiplier, and duration must be numbers"})
    if isinstance(data.get("duration_hours"), float) or isinstance(data.get("level"), float):
        return jsonify({"success": False, "error": "Level and duration must be whole numbers"})
    if level < 1 or duration_hours < 1 or multiplier <= 1:
        return jsonify({
            "success": False,
            "error": "Level and duration must be at least 1, and the multiplier must be above 1",
        })

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            try:
                await db.execute("""
                    INSERT INTO leveling_boost_rewards
                        (guild_id, level, multiplier, duration_hours)
                    VALUES (?, ?, ?, ?)
                """, (guild_id, level, multiplier, duration_hours))
                await db.commit()
            except Exception as exc:
                await db.execute("ROLLBACK")
                if "UNIQUE" in str(exc).upper():
                    return "That level already has an XP boost reward."
                raise
            return None

    error = run_async(save())
    if error:
        return jsonify({"success": False, "error": error})
    log_action(guild_id,
               f"Added level {level} XP boost reward: {multiplier}x for {duration_hours}h",
               "leveling")
    return jsonify({"success": True})


@api_bp.route("/leveling/boost-reward/<int:reward_id>", methods=["DELETE"])
@require_api_permission(LEVEL_ADMIN)
def delete_leveling_boost_reward(reward_id: int):
    guild_id = get_session_guild_id()

    async def delete():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM leveling_boost_rewards WHERE id=? AND guild_id=?",
                (reward_id, guild_id))
            await db.commit()

    run_async(delete())
    return jsonify({"success": True})


_SHOP_REWARD_TYPES = ("custom", "title", "potion", "temp_role")


@api_bp.route("/leveling/shop-rewards", methods=["GET"])
@require_api_permission(LEVEL_ADMIN)
def get_leveling_shop_rewards():
    guild_id = get_session_guild_id()

    async def fetch():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT r.id, r.level, r.item_id, r.quantity, s.name, s.type,
                       r.audience
                FROM leveling_shop_rewards r
                LEFT JOIN shop_items s
                  ON s.id = r.item_id AND s.guild_id = r.guild_id
                WHERE r.guild_id = ?
                ORDER BY r.level ASC, r.id ASC
            """, (guild_id,))
            rewards = await cursor.fetchall()
            cursor = await db.execute("""
                SELECT id, name, type, role_id, duration_hours, enabled
                FROM shop_items
                WHERE guild_id = ? AND type IN ('custom', 'title', 'potion', 'temp_role')
                ORDER BY name ASC, id ASC
            """, (guild_id,))
            products = await cursor.fetchall()
            return rewards, products

    rewards, products = run_async(fetch())
    return jsonify({
        "rewards": [{
            "id": r[0], "level": r[1], "item_id": r[2], "quantity": r[3],
            "name": r[4], "type": r[5], "audience": r[6],
        } for r in rewards],
        "products": [{
            "id": p[0], "name": p[1], "type": p[2],
            "role_id": str(p[3]) if p[3] is not None else None,
            "duration_hours": p[4], "enabled": p[5],
        } for p in products
          if not (p[2] == "custom" and p[3] and p[4] and int(p[4]) > 0)],
    })


@api_bp.route("/leveling/shop-reward", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def add_leveling_shop_reward():
    guild_id = get_session_guild_id()
    data = request.json or {}
    try:
        level = int(data.get("level"))
        item_id = int(data.get("item_id"))
        quantity = int(data.get("quantity"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Level, product, and quantity must be numbers"})
    if level <= 0 or item_id <= 0 or quantity < 1:
        return jsonify({"success": False, "error": "Level, product, and quantity must be at least 1"})
    audience = _reward_audience(data)
    if audience is None:
        return jsonify({"success": False, "error": "Audience must be 'everyone' or 'boosters'"})

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT type, role_id, duration_hours, xp_boost_multiplier
                FROM shop_items WHERE id=? AND guild_id=?
            """, (item_id, guild_id))
            item = await cursor.fetchone()
            if not item:
                return "That Shop product is not in this server."
            item_type, role_id, duration_hours, multiplier = item
            if item_type not in _SHOP_REWARD_TYPES:
                return "Only custom, title, potion, and temporary role products can be level rewards."
            if item_type == "custom" and role_id and duration_hours and int(duration_hours) > 0:
                return (
                    "Timed role-linked Items cannot be used as Leveling rewards. "
                    "Use a permanent role-linked Item or a temporary role product instead."
                )
            if item_type == "temp_role" and (not role_id or not duration_hours or int(duration_hours) <= 0):
                return "That temporary role product needs a role and a positive duration."
            if item_type == "potion" and (not multiplier or float(multiplier) <= 1 or not duration_hours):
                return "That potion needs an effect multiplier above 1 and a positive duration."
            try:
                await db.execute("""
                    INSERT INTO leveling_shop_rewards
                        (guild_id, level, item_id, quantity, audience)
                    VALUES (?, ?, ?, ?, ?)
                """, (guild_id, level, item_id, quantity, audience))
                await db.commit()
            except Exception as exc:
                await db.execute("ROLLBACK")
                if "UNIQUE" in str(exc).upper():
                    return "That product is already a reward at this level."
                raise
            return None

    error = run_async(save())
    if error:
        return jsonify({"success": False, "error": error})
    log_action(guild_id,
               f"Added level {level} shop reward: item {item_id} x{quantity}",
               "leveling")
    return jsonify({"success": True})


@api_bp.route("/leveling/shop-reward/<int:reward_id>", methods=["DELETE"])
@require_api_permission(LEVEL_ADMIN)
def delete_leveling_shop_reward(reward_id: int):
    guild_id = get_session_guild_id()

    async def delete():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM leveling_shop_rewards WHERE id=? AND guild_id=?",
                (reward_id, guild_id))
            await db.commit()

    run_async(delete())
    return jsonify({"success": True})


@api_bp.route("/leveling/reset-config", methods=["GET"])
@require_api_permission(LEVEL_ADMIN)
def get_leveling_reset_config():
    guild_id = get_session_guild_id()

    async def fetch():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT enabled, period, last_reset
                FROM leveling_reset_config WHERE guild_id = ?
            """, (guild_id,))
            row = await cursor.fetchone()
        if not row:
            return {"enabled": 0, "period": "weekly", "last_reset": None}
        return {"enabled": row[0], "period": row[1], "last_reset": row[2]}

    return jsonify({"config": run_async(fetch())})


@api_bp.route("/leveling/reset-config", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def save_leveling_reset_config():
    guild_id = get_session_guild_id()
    data     = request.json or {}
    period   = data.get("period", "weekly")
    if period not in ("weekly", "monthly"):
        return jsonify({"success": False, "error": "Period must be 'weekly' or 'monthly'"})
    enabled = int(bool(data.get("enabled")))

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT last_reset FROM leveling_reset_config WHERE guild_id = ?",
                (guild_id,))
            existing = await cursor.fetchone()
            last_reset = existing[0] if existing and existing[0] else \
                datetime.datetime.now(datetime.timezone.utc).isoformat()

            await db.execute("""
                INSERT INTO leveling_reset_config (guild_id, enabled, period, last_reset)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    period  = excluded.period
            """, (guild_id, enabled, period, last_reset))
            await db.commit()

    run_async(save())
    log_action(guild_id,
               f"{'Enabled' if enabled else 'Disabled'} {period} leaderboard reset",
               "leveling")
    return jsonify({"success": True})


@api_bp.route("/leveling/force-reset", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def force_leveling_reset():
    guild_id = get_session_guild_id()

    async def run():
        from cogs.leveling import perform_leaderboard_reset, get_reset_config
        cfg = await get_reset_config(guild_id)
        period = cfg.get("period") or "weekly"
        count = await perform_leaderboard_reset(guild_id, period)
        return count

    count = run_async(run())
    log_action(guild_id, f"Forced leaderboard reset ({count} members)", "leveling")
    return jsonify({"success": True, "count": count})


@api_bp.route("/leveling/bonus-roles", methods=["GET"])
@require_api_permission(LEVEL_ADMIN)
def get_bonus_roles():
    guild_id = get_session_guild_id()

    async def fetch():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, role_id, multiplier FROM leveling_bonus_roles
                WHERE guild_id = ? ORDER BY multiplier DESC
            """, (guild_id,))
            return await cursor.fetchall()

    rows = run_async(fetch())
    return jsonify({"roles": [
        {"id": r[0], "role_id": str(r[1]) if r[1] is not None else None, "multiplier": r[2]} for r in rows]})


@api_bp.route("/leveling/bonus-role", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def add_bonus_role():
    guild_id = get_session_guild_id()
    data     = request.json

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO leveling_bonus_roles (guild_id, role_id, multiplier)
                VALUES (?, ?, ?)
            """, (guild_id, data.get("role_id"), float(data.get("multiplier", 1.5))))
            await db.commit()

    run_async(save())
    return jsonify({"success": True})


@api_bp.route("/leveling/bonus-role/<int:role_id>", methods=["DELETE"])
@require_api_permission(LEVEL_ADMIN)
def delete_bonus_role(role_id: int):
    guild_id = get_session_guild_id()

    async def delete():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM leveling_bonus_roles WHERE id=? AND guild_id=?",
                (role_id, guild_id))
            await db.commit()

    run_async(delete())
    return jsonify({"success": True})


@api_bp.route("/leveling/blacklist", methods=["GET"])
@require_api_permission(LEVEL_ADMIN)
def get_blacklist():
    guild_id = get_session_guild_id()

    async def fetch():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, role_id FROM leveling_blacklist_roles
                WHERE guild_id = ?
            """, (guild_id,))
            return await cursor.fetchall()

    rows = run_async(fetch())
    return jsonify({"roles": [{"id": r[0], "role_id": str(r[1]) if r[1] is not None else None} for r in rows]})


@api_bp.route("/leveling/blacklist", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def add_blacklist():
    guild_id = get_session_guild_id()
    data     = request.json or {}
    raw_role = data.get("role_id")
    if not raw_role:
        return jsonify({"success": False, "error": "Role is required"}), 400
    str_role = str(raw_role).strip()

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                # Check collision with leveling_rewards
                cursor = await db.execute("""
                    SELECT 1 FROM leveling_rewards
                    WHERE guild_id = ? AND (role_id = ? OR role_id = ?)
                """, (guild_id, str_role, int(str_role) if str_role.isdigit() else str_role))
                if await cursor.fetchone():
                    await db.execute("ROLLBACK")
                    return {"success": False, "error": "This role is configured as a Level reward and cannot be blacklisted."}

                # Check duplicate in leveling_blacklist_roles
                cursor = await db.execute("""
                    SELECT 1 FROM leveling_blacklist_roles
                    WHERE guild_id = ? AND (role_id = ? OR role_id = ?)
                """, (guild_id, str_role, int(str_role) if str_role.isdigit() else str_role))
                if await cursor.fetchone():
                    await db.execute("ROLLBACK")
                    return {"success": False, "error": "Role is already blacklisted"}

                await db.execute("""
                    INSERT INTO leveling_blacklist_roles (guild_id, role_id)
                    VALUES (?, ?)
                """, (guild_id, str_role))
                await db.commit()
                return {"success": True}
            except Exception:
                await db.execute("ROLLBACK")
                raise

    result = run_async(save())
    if not result.get("success"):
        return jsonify(result), 400
    return jsonify(result)


@api_bp.route("/leveling/blacklist/<int:entry_id>", methods=["DELETE"])
@require_api_permission(LEVEL_ADMIN)
def delete_blacklist(entry_id: int):
    guild_id = get_session_guild_id()

    async def delete():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM leveling_blacklist_roles WHERE id=? AND guild_id=?",
                (entry_id, guild_id))
            await db.commit()

    run_async(delete())
    return jsonify({"success": True})


# ── Member Blacklist (Phase D3) ─────────────────────────────────────────────

@api_bp.route("/leveling/member-blacklist", methods=["GET"])
@require_api_permission(LEVEL_ADMIN)
def get_member_blacklist_api():
    guild_id = get_session_guild_id()
    from utils.level_claims import get_member_blacklist_entries
    entries = run_async(get_member_blacklist_entries(guild_id))
    return jsonify({"success": True, "members": entries})


@api_bp.route("/leveling/member-blacklist", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def add_member_blacklist_api():
    guild_id = get_session_guild_id()
    data     = request.json or {}
    raw_uid  = data.get("user_id")
    reason   = str(data.get("reason", "") or "").strip()
    try:
        uid_str = str(raw_uid).strip()
        if not uid_str.isascii() or not uid_str.isdigit():
            raise ValueError
        user_id = int(uid_str)
        if not 0 < user_id <= 2**63 - 1:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid user_id"}), 400

    actor_id = current_user_id()
    from utils.level_claims import blacklist_member
    result = run_async(blacklist_member(guild_id, user_id, actor_id=actor_id, reason=reason))
    if not result.get("success"):
        status = 409 if result.get("already_blacklisted") else 400
        return jsonify(result), status

    log_action(guild_id, f"Blacklisted member {user_id}: {reason or 'no reason'}", "leveling")
    return jsonify(result)


@api_bp.route("/leveling/member-blacklist/<int:user_id>", methods=["DELETE"])
@require_api_permission(LEVEL_ADMIN)
def remove_member_blacklist_api(user_id: int):
    if not 0 < user_id <= 2**63 - 1:
        return jsonify({"success": False, "error": "Invalid user_id"}), 400
    guild_id = get_session_guild_id()
    actor_id = current_user_id()
    from utils.level_claims import unblacklist_member
    result = run_async(unblacklist_member(guild_id, user_id, actor_id=actor_id))
    if not result.get("success"):
        status = 404 if result.get("not_blacklisted") else 400
        return jsonify(result), status

    log_action(guild_id, f"Unblacklisted member {user_id}", "leveling")
    return jsonify(result)


@api_bp.route("/leveling/member-blacklist/retry-roles", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def retry_member_blacklist_roles_api():
    guild_id = get_session_guild_id()
    data     = request.json or {}
    raw_uid  = data.get("user_id")
    try:
        uid_str = str(raw_uid).strip()
        if not uid_str.isascii() or not uid_str.isdigit():
            raise ValueError
        user_id = int(uid_str)
        if not 0 < user_id <= 2**63 - 1:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid user_id"}), 400

    from utils.level_claims import retry_blacklist_role_removal
    result = run_async(retry_blacklist_role_removal(guild_id, user_id))
    if not result.get("success"):
        return jsonify(result), 400
    return jsonify(result)


# ── Prestige (finalized Prestige system) ────────────────────────────────────
#
# Same LEVEL_ADMIN gate + guild-scoped CRUD shape as the leveling
# reward/bonus-role/blacklist routes directly above. All state and rule
# enforcement (purchase, sequential progression, effective/booster VI,
# multipliers) live in utils/prestige.py. These routes are only the
# dashboard CRUD surface for prestige_config (enabled + per-tier
# multipliers) and prestige_roles (tier -> role_id mapping).

PRESTIGE_MULTIPLIER_MAX = 100.0   # sanity cap; a multiplier must also be > 0


def _validate_prestige_tiers(raw_tiers):
    """Returns ({tier: {coins, diamonds}}, error). All-or-nothing: any bad entry
    rejects the whole save with a message naming it, so "Saved" always means
    every submitted tier was stored."""
    import math
    if not isinstance(raw_tiers, dict):
        return None, "Tier multipliers must be an object keyed by tier number."
    tiers = {}
    for k, v in raw_tiers.items():
        try:
            tier = int(k)
        except (TypeError, ValueError):
            return None, f"Unknown Prestige tier {k!r}."
        if tier not in (1, 2, 3, 4, 5, 6):
            return None, f"Prestige tier {k!r} does not exist (tiers are 1 to 6)."
        if not isinstance(v, dict):
            return None, f"Tier {tier} needs both a coins and a diamonds multiplier."
        entry = {}
        for cur in ("coins", "diamonds"):
            raw = v.get(cur)
            if raw is None or isinstance(raw, bool) or (isinstance(raw, str) and not raw.strip()):
                return None, f"Tier {tier} {cur} multiplier is required."
            try:
                number = float(raw)
            except (TypeError, ValueError):
                return None, f"Tier {tier} {cur} multiplier must be a number."
            if not math.isfinite(number) or not 0 < number <= PRESTIGE_MULTIPLIER_MAX:
                return None, (f"Tier {tier} {cur} multiplier must be greater than 0 "
                              f"and at most {PRESTIGE_MULTIPLIER_MAX:g}.")
            entry[cur] = number
        tiers[tier] = entry
    return tiers, None


@api_bp.route("/leveling/prestige-config", methods=["GET"])
@require_api_permission(LEVEL_ADMIN)
def get_prestige_config_api():
    from utils.prestige import get_prestige_config as _get_prestige_config, DEFAULT_TIER_MULTIPLIERS
    guild_id = get_session_guild_id()
    config = run_async(_get_prestige_config(guild_id))
    # Show what the earn engine will actually apply: a tier with no stored row
    # falls back to the locked default (utils.prestige.get_effective_prestige_multipliers).
    stored = config.get("tiers") or {}
    config["tiers"] = {t: (stored.get(t) or dict(DEFAULT_TIER_MULTIPLIERS[t])) for t in (1, 2, 3, 4, 5, 6)}
    return jsonify({"config": config})


@api_bp.route("/leveling/prestige-config", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def save_prestige_config_api():
    guild_id = get_session_guild_id()
    data     = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "Send the Prestige settings as a JSON object."}), 400

    # ``enabled`` is only written when the request carries it; leaving it out
    # must not re-enable a system an admin switched off.
    enabled = None
    if "enabled" in data:
        if not isinstance(data["enabled"], (bool, int)) or data["enabled"] not in (0, 1):
            return jsonify({"success": False, "error": "Enabled must be true or false."}), 400
        enabled = int(data["enabled"])

    tiers = None
    if data.get("tiers") is not None:
        tiers, error = _validate_prestige_tiers(data["tiers"])
        if error:
            return jsonify({"success": False, "error": error}), 400

    from utils.prestige import set_prestige_multipliers

    async def save():
        await set_prestige_multipliers(guild_id, enabled=enabled, tiers=tiers)

    run_async(save())
    log_action(guild_id,
               "Updated prestige config"
               + (f": enabled={bool(enabled)}" if enabled is not None else ""),
               "leveling")
    return jsonify({"success": True})


@api_bp.route("/leveling/prestige-roles", methods=["GET"])
@require_api_permission(LEVEL_ADMIN)
def get_prestige_roles_api():
    from utils.prestige import get_prestige_roles as _get_prestige_roles
    guild_id = get_session_guild_id()
    raw_roles = run_async(_get_prestige_roles(guild_id))
    if isinstance(raw_roles, dict):
        roles_out = {str(k): (str(v) if v is not None else None) for k, v in raw_roles.items()}
    elif isinstance(raw_roles, list):
        roles_out = [
            dict(r, role_id=(str(r["role_id"]) if r.get("role_id") is not None else None))
            for r in raw_roles
        ]
    else:
        roles_out = raw_roles
    return jsonify({"roles": roles_out})


@api_bp.route("/leveling/prestige-role", methods=["POST"])
@require_api_permission(LEVEL_ADMIN)
def add_prestige_role_api():
    guild_id = get_session_guild_id()
    data     = request.json or {}
    try:
        tier = int(data.get("tier"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "tier must be a number"}), 400
    role_id = data.get("role_id")
    if tier <= 0 or not role_id:
        return jsonify({"success": False, "error": "tier and role_id are required"}), 400

    async def get_existing_role():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("SELECT role_id FROM prestige_roles WHERE guild_id=? AND tier=?", (guild_id, tier))
            row = await cursor.fetchone()
            return row[0] if row else None

    existing_role_id = run_async(get_existing_role())
    from dashboard.utils.role_validation import validate_assignable_role
    valid, err = validate_assignable_role(guild_id, role_id, existing_role_id)
    if not valid:
        return jsonify({"success": False, "error": f"Invalid Prestige Role: {err}"}), 400

    # ── Blocker 3: duplicate role mapping detection ──
    # Never silently collapse the same Discord role assigned to two Prestige tiers.
    async def _check_duplicate():
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT tier FROM prestige_roles WHERE guild_id=? AND role_id=? AND tier != ?",
                (guild_id, str(role_id), tier),
            )
            row = await cur.fetchone()
            return row[0] if row else None
    dup_tier = run_async(_check_duplicate())
    if dup_tier is not None:
        from utils.prestige import tier_label as _tl
        return jsonify({
            "success": False,
            "error": f"Duplicate Prestige role mapping: role {role_id} already assigned to Prestige {_tl(int(dup_tier))} — each tier must use a unique role"
        }), 400

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO prestige_roles (guild_id, tier, role_id)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id, tier) DO UPDATE SET
                    role_id = excluded.role_id
            """, (guild_id, tier, str(role_id)))
            await db.commit()

    run_async(save())
    log_action(guild_id, f"Set prestige tier {tier} role", "leveling")
    return jsonify({"success": True})


@api_bp.route("/leveling/prestige-role/<int:entry_id>", methods=["DELETE"])
@require_api_permission(LEVEL_ADMIN)
def delete_prestige_role_api(entry_id: int):
    guild_id = get_session_guild_id()

    async def delete():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM prestige_roles WHERE id=? AND guild_id=?",
                (entry_id, guild_id))
            await db.commit()

    run_async(delete())
    return jsonify({"success": True})


