import aiosqlite
from flask import jsonify, request
from database import DB_PATH
from dashboard.utils.async_utils import run_async
from dashboard.permissions import (
    get_session_guild_id, log_action, require_api_permission, LEVEL_ADMIN,
)
from dashboard.api import api_bp

# ── Trade (dashboard read-only page) ────────────────────────────────────────
#
# Trade System (utils/trade_engine.py, cogs/trade.py) shipped pass #15,
# Discord-side only. This is the optional dashboard follow-up flagged in
# STATUS.md/memory since pass #15 — a read-only history view, same shape
# as dashboard/api/misc.py's /ledger and /inventory routes. Reuses
# utils.trade_engine.get_trade_history() rather than re-declaring the
# query here, same principle as every other "dashboard API wraps an
# existing engine function" route in this project
# (dashboard/api/leveling.py's prestige routes, dashboard/api/minigames.py).
#
# No write routes here on purpose — trades are only ever created through
# the /trade Discord UI's atomic execute_trade() (live balance/inventory
# re-validation happens inside that transaction). A dashboard "create/edit
# trade" surface would need to reimplement that same re-validation to be
# safe, which is out of scope for what Dark asked for (history view only).
#
# dark-fixes pass #18 (username resolver rollout, task #4 of 6): trades
# only ever stored user_a/user_b as raw IDs — no snapshot, same "ID only"
# bucket as Economy. One batched resolve_users() call per request covering
# both sides of every trade on the page, returned alongside the trade rows
# as `user_map` so the client renders it in a single pass instead of
# firing a lookup per row. Mirrors dashboard/api/economy_shop.py's
# server-rendered pattern, except this page renders client-side (JS
# builds the table from fetch()), so the map travels in the JSON payload
# and dashboard.js's userIdentityHtml() (the JS twin of
# dashboard/utils/user_identity.py) renders it — same visual component,
# different render path.


@api_bp.route("/trade/history")
@require_api_permission(LEVEL_ADMIN)
def api_trade_history():
    guild_id = get_session_guild_id()
    user_id  = request.args.get("user_id")
    # Guarded parse, same shape as dashboard/api/missions.py's completions
    # route: ?limit=abc used to raise a bare 500, and a negative limit was
    # passed straight to SQLite, where LIMIT -1 means "no limit at all" —
    # i.e. a caller could ask for the guild's entire trade history.
    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, 500))

    # Same guarded-parse stance as ?limit, one step stricter: ?user_id=abc
    # used to raise a bare 500 from int() inside the async body below. A
    # non-numeric id is a malformed request, not a server fault, so it is
    # answered as 400 with the same JSON error shape the other API routes
    # use instead of a traceback page.
    if user_id:
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return jsonify({"success": False,
                            "error": "user_id must be a numeric Discord ID"}), 400
    else:
        # Absent or empty (?user_id=) keeps its old meaning: the guild's
        # whole history rather than a single member's.
        user_id = None

    async def fetch():
        from utils.trade_engine import get_trade_history
        return await get_trade_history(guild_id, user_id, limit=limit)

    rows = run_async(fetch())

    # Snowflake safety: user IDs travel to the client as STRINGS, not JSON
    # numbers. Discord snowflakes (~1.7e18) exceed JS's
    # Number.MAX_SAFE_INTEGER (2^53), so if user_a/user_b were serialized
    # as numbers, JSON.parse() would silently corrupt their trailing
    # digits (704453350384730200 → …240) and the userMap[t.user_a]
    # lookup in trade.html would never match the user_map keys (whose
    # digits ARE exact — Python int keys stringify losslessly in JSON).
    # Every client-side consumer of this payload uses the value only for
    # display + map lookup, so string form is safe everywhere.
    rows = [{**t, "user_a": str(t["user_a"]), "user_b": str(t["user_b"])}
            for t in rows]

    async def resolve():
        from utils.discord_user_cache import resolve_users
        ids = set()
        for t in rows:
            ids.add(t["user_a"])
            ids.add(t["user_b"])
        if not ids:
            return {}
        return await resolve_users(guild_id, list(ids))

    user_map = run_async(resolve())
    return jsonify({"trades": rows, "guild_id": guild_id, "user_map": user_map})
