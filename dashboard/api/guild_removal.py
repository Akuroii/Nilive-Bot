"""Remove the bot from an arbitrary guild and permanently block it — owner/developer only.

This is the dashboard-side escape hatch behind the red "Remove Bot" action on
the server-picker page (``dashboard/templates/server_select.html``). The bot
process holds the gateway connection; the dashboard does not, so removal goes
through the documented REST call ``DELETE /users/@me/guilds/{guild_id}`` with
the same ``DISCORD_TOKEN`` the rest of the dashboard uses for bot REST calls.

Guarantees enforced here (never delegated to the frontend or Discord
permissions):

  * dashboard session auth, then ONLY ``OWNER_ID`` / ``DEV_ID`` (the
    ``TRUSTED_DISCORD_IDS`` owner+developer set) may proceed;
  * CSRF is enforced by the shared ``/api`` before_request hook
    (``X-CSRF-Token`` must match the session);
  * guilds protected by ``ALLOWED_GUILD_IDS`` are refused, evaluated with the
    existing allowlist parsing logic (``utils.guild_allowlist.get_config``);
  * the caller must type the server's name exactly as confirmation;
  * the ``blocked_guilds`` row is written BEFORE any Discord call, so a failed
    removal still leaves the server blocked (the bot leaves on its next
    ``on_guild_join`` / startup sweep);
  * the action is recorded in the existing ``audit_log`` via ``log_action``.

Guild economy/inventory/level/settings rows are NEVER touched;
``on_guild_remove`` updates ``bot_guilds`` when the gateway event arrives.
"""
import os

import requests as _req
from flask import jsonify, request

from database import TRUSTED_DISCORD_IDS
from dashboard.api import api_bp
from dashboard.auth import (
    DISCORD_API, current_user_id, fetch_bot_guilds_full,
    is_session_valid, refresh_session_if_needed,
)
from dashboard.permissions import log_action
from dashboard.utils.async_utils import run_async
from utils import guild_allowlist, guild_blocklist

PAGE = "server_select"


def _json_error(message, status, **extra):
    payload = {"success": False, "error": message}
    payload.update(extra)
    return jsonify(payload), status


def _discord_error_message(resp) -> str:
    """Extract a short, token-free reason from a non-success Discord response."""
    try:
        data = resp.json()
        msg = data.get("message") if isinstance(data, dict) else None
        if isinstance(msg, str) and msg.strip():
            return f"HTTP {resp.status_code}: {msg.strip()[:200]}"
    except Exception:
        pass
    if resp.status_code == 429:
        return "Discord rate-limited the request (HTTP 429). Try again shortly."
    return f"Discord HTTP {resp.status_code}"


@api_bp.route("/remove-bot/<int:guild_id>", methods=["POST"])
def remove_bot_from_guild(guild_id: int):
    if not is_session_valid():
        return _json_error("Not authenticated", 401)
    refresh_session_if_needed()

    # ONLY the bot owner or an authorized developer. Guild-blind on purpose:
    # this acts on an arbitrary guild selected in the server picker, so the
    # guild-scoped permission levels must not be involved.
    user_id = current_user_id()
    try:
        trusted = int(user_id) in TRUSTED_DISCORD_IDS if user_id is not None else False
    except (TypeError, ValueError):
        trusted = False
    if not trusted:
        return _json_error(
            "This action is restricted to the bot owner and developers.", 403)

    if not 0 < int(guild_id) <= 2**63 - 1:
        return _json_error("Malformed guild ID.", 400)

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        body = request.form.to_dict() if request.form else {}
    confirmation = str(body.get("confirmation") or "").strip()
    client_name = str(body.get("guild_name") or "").strip()
    reason = str(body.get("reason") or "").strip()[:500]

    # A guild on the allowlist is protected — the existing parsing logic
    # decides what is on the list (fail-safe: unparsable list => feature off,
    # ids never match).
    if int(guild_id) in guild_allowlist.get_config().ids:
        return _json_error(
            "That server is protected by ALLOWED_GUILD_IDS. "
            "Remove it from the list first if you really mean it.",
            409, code="allowlisted")

    # Resolve the server name to confirm against: the live bot-guild list is
    # authoritative for "what the dashboard showed"; a blocked row (re-block
    # attempt) and finally the client-displayed name are fallbacks.
    known_name = None
    try:
        for g in fetch_bot_guilds_full():
            if str(g.get("id")) == str(guild_id):
                known_name = str(g.get("name") or "").strip() or None
                break
    except Exception as exc:
        print(f"[REMOVE-BOT] bot guild discovery failed: {type(exc).__name__}")
    if known_name is None:
        try:
            row = run_async(guild_blocklist.get_blocked_guild(guild_id))
            if row:
                known_name = (row.get("guild_name") or "").strip() or None
        except Exception as exc:
            print(f"[REMOVE-BOT] blocked_guilds lookup failed: {type(exc).__name__}")
    expected = known_name or client_name
    if not expected:
        return _json_error(
            "Could not determine the server's name. Refresh the page and try again.", 400)
    if confirmation != expected:
        return _json_error(
            "Confirmation did not match — type the server's name exactly.",
            422, code="confirmation_mismatch")

    # 1) Persist the block FIRST. Even if Discord errors/times out below, the
    #    guild stays blocked and the bot will leave on its next join/restart.
    note = reason or "Removed via dashboard"
    try:
        run_async(guild_blocklist.block_guild(guild_id, expected, note, user_id))
    except Exception as exc:
        print(f"[REMOVE-BOT] could not write blocked_guilds for guild {guild_id}: "
              f"{type(exc).__name__}")
        return _json_error(
            "Could not record the blocklist entry; the bot was NOT removed. "
            "Try again.", 500)

    # 2) Discord removal via REST (the dashboard has no gateway connection).
    token = os.getenv("DISCORD_TOKEN", "").strip()
    status_code = None
    ok = False
    already_absent = False
    if not token:
        detail = "DISCORD_TOKEN is not configured on the dashboard service."
    else:
        detail = None
        try:
            resp = _req.delete(
                f"{DISCORD_API}/users/@me/guilds/{int(guild_id)}",
                headers={"Authorization": f"Bot {token}"},
                timeout=10,
            )
            status_code = resp.status_code
            if resp.status_code == 204:
                ok = True
            elif resp.status_code == 404:
                # Already gone — idempotent success; the block still stands.
                ok = True
                already_absent = True
            else:
                detail = _discord_error_message(resp)
        except Exception as exc:  # timeout / DNS / connection — never leak details
            detail = f"Discord request failed ({type(exc).__name__})."

    outcome = "already absent" if already_absent else ("removed" if ok else "removal FAILED")

    # 3) Audit either way — who asked, why, and how Discord answered.
    try:
        log_action(
            guild_id,
            f"Remove Bot from server ({outcome})",
            PAGE,
            details=(f"initiated_by={int(user_id)}; reason={note}; "
                     f"discord_status={status_code if status_code is not None else 'n/a'}"),
            target_id=int(guild_id),
            target_name=expected,
        )
    except Exception as exc:
        print(f"[REMOVE-BOT] audit log failed: {type(exc).__name__}")

    if ok:
        return jsonify({
            "success": True,
            "blocked": True,
            "guild_id": str(guild_id),
            "status": "already_absent" if already_absent else "removed",
            "message": ("The bot was already absent; the server is blocked."
                        if already_absent else
                        "The bot left the server and it is permanently blocked."),
        })
    return _json_error(
        f"Block saved, but the Discord removal failed: {detail} "
        "The server stays blocked — the bot will leave on its next join/restart.",
        502, code="removal_failed", blocked=True,
        discord_status=status_code)
