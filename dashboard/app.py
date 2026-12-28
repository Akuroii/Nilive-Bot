import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

# Must execute BEFORE importing database or dashboard.auth so DB_PATH,
# NERO_ENVIRONMENT, OWNER_ID, and OAuth/Bot env vars read the same .env
# configuration as main.py regardless of how the process is launched.
load_dotenv()

import contextlib
from datetime import datetime, timedelta, timezone
import json
import math
import secrets
import threading
import time
from functools import wraps
import aiosqlite
from flask import (
    Flask, redirect, url_for, session,
    request, render_template, jsonify, abort,
)
from database import DB_PATH, init_db, NERO_ENVIRONMENT
from dashboard.utils.async_utils import run_async
from dashboard.auth import (
    login_required, create_session, clear_session, is_session_valid,
    get_discord_oauth_url, get_discord_command_permissions_oauth_url,
    exchange_code, fetch_discord_user, fetch_discord_guilds,
    current_user, current_user_id, verify_oauth_state,
    consume_oauth_remember, consume_oauth_flow_context,
    clear_pending_oauth_flow, get_session_discovery_token,
    require_privileged_oauth_token,
)
from dashboard.oauth_vault import (
    COMMAND_PERMISSIONS_OAUTH_SCOPES, DEFAULT_OAUTH_SCOPES,
    TokenVaultConfigError, delete_oauth_token,
    enforce_startup_encryption_config, has_required_scopes,
    normalize_scopes, store_oauth_tokens,
    validate_token_encryption_config,
)
from dashboard.permissions import (
    require_page, require_api_permission, get_current_user_context, log_action,
    get_session_guild_id, set_session_guild,
    require_bot_owner, is_trusted_super_admin,
    LEVEL_RANK, LEVEL_OWNER, _get_permission_level,
    user_can_access_page,
)
from dashboard.api import api_bp
from utils.xp_calculator import calculate_level_from_xp
from utils.formatters import format_relative, format_timestamp
from utils.discord_limits import limits_payload

app = Flask(__name__,
            template_folder="templates",
            static_folder="static")

_secret_key = os.getenv("SECRET_KEY", "").strip()
if not _secret_key:
    print("=" * 60)
    print("FATAL: SECRET_KEY is missing or empty.")
    print("  -> Dashboard sessions (including the CSRF token and the")
    print("     logged-in user's identity) are signed with this key.")
    print("     Running with no key, or a hardcoded fallback checked")
    print("     into source control, lets an attacker who knows that")
    print("     value forge a valid session for ANY user, including")
    print("     the owner, with no login required.")
    print("  -> Set SECRET_KEY in Railway > your service > Variables")
    print("     to a long random value, e.g.:")
    print("       python -c \"import secrets; print(secrets.token_hex(32))\"")
    print("=" * 60)
    sys.exit(1)
if len(_secret_key) < 32:
    print("=" * 60)
    print("WARNING: SECRET_KEY is set but shorter than 32 characters.")
    print("  -> A short/guessable key is still forgeable. Generate a")
    print("     longer one with:")
    print("       python -c \"import secrets; print(secrets.token_hex(32))\"")
    print("  -> Continuing anyway, but treat this as urgent to rotate.")
    print("=" * 60)

app.secret_key = _secret_key
if __name__ == "__main__":
    enforce_startup_encryption_config()
app.config["PERMANENT_SESSION_LIFETIME"] = 60 * 60 * 24 * 7

# SECURITY FIX: the session cookie (which carries the signed user
# identity + CSRF token) previously had no explicit Secure/HttpOnly/
# SameSite flags, so Flask's defaults applied — HttpOnly is on by
# default, but Secure is NOT, meaning the cookie could legally be sent
# over a plain HTTP connection if one ever existed in the request path
# (a misconfigured proxy, HTTP-only health checks hitting the same
# host, etc). SameSite=Lax blocks the cookie being sent on cross-site
# requests except top-level GET navigations (the normal case for
# following a link here), which is good baseline CSRF-adjacent
# hardening on top of the existing X-CSRF-Token mechanism, not a
# replacement for it.
#
# DASHBOARD_FORCE_HTTP is an explicit, opt-in escape hatch for local
# dev over plain http://localhost — Secure cookies are simply never
# sent by browsers over HTTP, so leaving Secure on in that setup would
# make login appear to silently fail with no obvious cause. Unset (the
# default) is correct for the real Oracle Cloud deployment, which
# should terminate TLS in front of the app.
_force_http = os.getenv("DASHBOARD_FORCE_HTTP", "").strip().lower() in ("1", "true", "yes")
app.config["SESSION_COOKIE_SECURE"]   = not _force_http
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

app.register_blueprint(api_bp)

print("Initializing database (dashboard process)...")
run_async(init_db())
print("Database ready (dashboard process).")


_CSRF_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# "api.remove_bot_from_guild" is registered on the shared /api blueprint, so its
# Flask endpoint name carries the blueprint prefix. It targets an arbitrary
# guild from the server picker (like the two endpoints above), so the active
# session-guild context check must not apply to it.
_GLOBAL_API_ENDPOINTS = {"api_user_servers", "api_invite_bot", "api.remove_bot_from_guild"}


def _require_form_csrf() -> None:
    submitted_token = request.form.get("csrf_token", "")
    expected_token = session.get("csrf_token") or ""
    if (
        not submitted_token
        or not expected_token
        or not secrets.compare_digest(submitted_token.encode(), expected_token.encode())
    ):
        abort(403)


@app.errorhandler(TokenVaultConfigError)
def _handle_token_vault_config_error(_exc: TokenVaultConfigError):
    if request.path.startswith("/api/"):
        return jsonify({
            "success": False,
            "error": "OAuth token encryption is unavailable.",
        }), 503
    return (
        "OAuth token encryption is unavailable.",
        503,
        {"Content-Type": "text/plain; charset=utf-8"},
    )


@app.before_request
def _enforce_csrf_and_guild_context():
    if not request.path.startswith("/api/"):
        return
    if request.method not in _CSRF_SAFE_METHODS:
        session_token = session.get("csrf_token")
        header_token = request.headers.get("X-CSRF-Token", "")
        if not session_token or not header_token or header_token != session_token:
            return jsonify({
                "success": False,
                "error": "CSRF validation failed. Refresh the page and try again.",
            }), 403

    # Guild context consistency check on guild-scoped API endpoints
    if request.endpoint in _GLOBAL_API_ENDPOINTS:
        return

    raw_client_gid = request.headers.get("X-Guild-ID")
    if raw_client_gid is not None:
        client_gid_str = raw_client_gid.strip()
        if (not client_gid_str.isascii() or not client_gid_str.isdigit()
                or len(client_gid_str) > 19 or not 0 < int(client_gid_str) <= 2**63 - 1):
            return jsonify({
                "success": False,
                "error": "Malformed guild context header",
                "code": "MALFORMED_GUILD_CONTEXT",
            }), 400
        client_gid = int(client_gid_str)
        active_gid = session.get("guild_id")
        if active_gid is not None and str(active_gid) != str(client_gid):
            return jsonify({
                "success": False,
                "error": "Active server changed in another window.",
                "code": "GUILD_CONTEXT_MISMATCH",
                "expected_guild_id": client_gid,
                "active_guild_id": active_gid,
            }), 409


def render(template, **ctx):
    return render_template(template, **ctx)


# SECURITY FIX: baseline response security headers — none of these
# were set anywhere before. Frame/MIME/referrer hardening is
# unconditional; HSTS only makes sense once the connection is actually
# HTTPS (harmless but pointless over plain HTTP dev), so it's skipped
# when DASHBOARD_FORCE_HTTP opts out of Secure cookies too.
#
# img-src is deliberately looser than a strict "self + Discord's CDN
# only" policy would be. Several existing, intentional features let an
# admin paste an arbitrary image URL — Embed Builder's thumbnail/image
# fields, Welcome's embed images, Bot Profile's avatar/banner preview,
# ticket category embeds, Creator Hub's YouTube/Twitch thumbnails —
# none of which are limited to Discord's CDN. A stricter img-src would
# silently break every one of those previews with no visible error
# beyond "the image just doesn't show up". Allowing any https: image
# source keeps that intact while still blocking plain-http image loads.
#
# `blob:` is in img-src for exactly the reason that paragraph above
# describes in the abstract: the Embed Builder previews files that were
# never uploaded anywhere (browser-side File objects, shown via
# URL.createObjectURL). Without `blob:` the <img> src resolves fine in
# the DOM and *still* renders nothing — no failed request, no network
# entry, one console line — which is indistinguishable from "the
# attachment feature is broken" from the admin's seat. Same-origin blobs
# carry no third-party read capability, so this doesn't widen the policy
# in any meaningful way; the client side degrades to CSP-proof
# `data:` URIs anyway if this is ever tightened again
# (EmbedComposer.previewUrlFor / canRenderBlobUrls).
@app.after_request
def _set_security_headers(response):
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if not _force_http:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://unpkg.com https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: blob: https:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'"
    )
    return response


# SECURITY FIX: /login, /discord_login, and /callback are the only
# routes reachable with zero authentication at all — everything else
# sits behind @login_required or @require_page. Nothing previously
# rate-limited repeated hits against them, which matters most for
# /callback (repeatedly replaying/guessing an authorization code) and
# /discord_login (hammering the OAuth redirect). Keyed by remote IP; a
# small in-memory sliding window, not a distributed store — sufficient
# for this project's actual scale (a handful of trusted admins), not
# meant to survive a multi-instance deployment. Same opportunistic-
# prune shape already used for the cooldown dicts in cogs/economy.py,
# cogs/triggers.py, and main.py.
_rate_limit_buckets: dict[str, list] = {}


def rate_limit(max_requests: int, window_seconds: int):
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            key = f"{request.remote_addr}:{f.__name__}"
            now = time.time()
            bucket = _rate_limit_buckets.get(key, [])
            bucket = [t for t in bucket if now - t < window_seconds]
            if len(bucket) >= max_requests:
                abort(429)
            bucket.append(now)
            _rate_limit_buckets[key] = bucket

            if len(_rate_limit_buckets) > 2000:
                cutoff = now - window_seconds
                for k in [k for k, v in _rate_limit_buckets.items()
                          if not v or v[-1] < cutoff]:
                    del _rate_limit_buckets[k]

            return f(*args, **kwargs)
        return wrapped
    return decorator


@app.errorhandler(429)
def rate_limited(e):
    return jsonify({"success": False, "error": "Too many requests — try again shortly."}), 429


# staging-db feature: makes nero_environment/is_staging available to
# EVERY template render (context processors apply globally, not just
# to calls through this file's render() helper) — used by the staging
# banner in base.html, the staging badge on login.html, and the
# Environment row on health.html.
@app.context_processor
def inject_environment():
    return {
        "nero_environment": NERO_ENVIRONMENT,
        "is_staging": NERO_ENVIRONMENT == "staging",
        "is_demo": os.getenv("DASHBOARD_DEMO_LOGIN") == "1",
    }


# Currency display config for EVERY template render, not just /economy.
#
# Economy owns the currency configuration; the dashboard consumes it. A
# context processor (rather than passing `currency` from each of the ~20
# admin page routes) is what makes "configure once, applied everywhere" true
# by construction — no page can forget the guild's currency, and no page
# can invent its own default name. Values passed explicitly by a route win
# (Flask re-applies the view context last), so routes that already pass
# `currency`/`currency_defaults` keep working unchanged.
#
# Safe with no session (login, server-select): the helper falls back to the
# shipped defaults from utils.currency and never raises.
# The success/check indicator, server-rendered. Same treatment as the
# currency config above: one resolver (utils/emoji.py owns the id), and a
# global helper so no template has to know how a Discord emoji becomes
# HTML. See dashboard/utils/check_icon.py.
@app.context_processor
def inject_check_icon():
    from dashboard.utils.check_icon import check_icon_html, check_icon_css
    return {
        "check_icon": check_icon_html(),
        "check_icon_css": check_icon_css(),
    }


@app.context_processor
def inject_preview_build():
    """Whether the preview build is enabled (NERO_PREVIEW_BUILD=1).

    base.html uses it for one extra navigation entry pointing at the new
    message editor. The flag is read at import time next to the route itself,
    so the link and the route always appear (or disappear) together; every
    normal deployment keeps a byte-identical sidebar.
    """
    return {"nero_preview_build": os.getenv("NERO_PREVIEW_BUILD") == "1"}


@app.context_processor
def inject_currency():
    from dashboard.permissions import get_session_guild_id
    from dashboard.utils.currency_ctx import context as _currency_context
    try:
        guild_id = get_session_guild_id()
    except Exception:
        guild_id = None
    return _currency_context(guild_id)


# ── Error handlers ─────────────────────────────────────────────────────────────

@app.errorhandler(403)
def forbidden(e):
    return render_template("errors/403.html"), 403


@app.errorhandler(404)
def not_found(e):
    return render_template("errors/404.html"), 404


@app.errorhandler(500)
def server_error(e):
    return render_template("errors/500.html"), 500


# ── Auth routes ────────────────────────────────────────────────────────────────

@app.route("/login")
@rate_limit(20, 60)
def login():
    if session.get("user"):
        return redirect(url_for("server_select"))
    return render_template("login.html")


@app.route("/discord_login")
@rate_limit(10, 60)
def discord_login():
    # SECURITY FIX: the OAuth authorize URL previously carried no
    # `state` parameter at all — textbook OAuth CSRF: nothing stopped
    # an attacker from tricking a victim's browser into completing an
    # authorization flow the attacker initiated (e.g. to bind the
    # victim's session to an attacker-controlled Discord account, or
    # replay a captured callback URL). get_discord_oauth_url() now
    # mints a random state, stashes it in the session, and /callback
    # below verifies the round-tripped value matches before doing
    # anything else.
    #
    # BUGFIX, same change: `remember` was previously read from
    # request.args at /callback, but Discord's redirect_uri is a
    # fixed, pre-registered value — nothing about the ORIGINAL
    # /discord_login request (including ?remember=1) survives the
    # round trip to Discord and back. "Remember me" was silently a
    # no-op regardless of the checkbox. It's now stashed in the
    # session here (alongside state) and read back by
    # consume_oauth_remember() in /callback, which actually survives
    # the redirect.
    remember = request.args.get("remember") == "1"
    return redirect(get_discord_oauth_url(remember=remember))


@app.route("/auth/discord/command-permissions")
@rate_limit(10, 60)
@require_page("commands")
def discord_command_permissions_oauth():
    user_id = current_user_id()
    guild_id = get_session_guild_id()
    if not user_id or not guild_id:
        abort(403)
    return redirect(
        get_discord_command_permissions_oauth_url(
            initiating_user_id=int(user_id),
            guild_id=int(guild_id),
        )
    )


@app.route("/callback")
@rate_limit(15, 60)
def callback():
    code = request.args.get("code")
    state = request.args.get("state")
    oauth_error = request.args.get("error")
    flow = consume_oauth_flow_context(state)

    if flow["intent"] == "command_permissions":
        if not is_session_valid():
            return redirect(url_for("login"))
        active_uid = current_user_id()
        expected_uid = flow["expected_user_id"]
        preserve_gid = flow["preserve_guild_id"]
        active_gid = get_session_guild_id()
        if (
            not flow["context_valid"]
            or not flow["state_valid"]
            or not active_uid
            or not expected_uid
            or int(active_uid) != int(expected_uid)
            or not preserve_gid
            or not active_gid
            or int(active_gid) != int(preserve_gid)
        ):
            abort(403)
        if oauth_error:
            return redirect(url_for("commands_dashboard"))
        if not code:
            abort(400)

        validate_token_encryption_config()
        level = run_async(_get_permission_level(int(preserve_gid), int(expected_uid)))
        if not user_can_access_page(level, "commands"):
            abort(403)

        tokens = exchange_code(code)
        if not tokens or not isinstance(tokens.get("access_token"), str) or not tokens["access_token"].strip():
            abort(400)

        granted_scopes = normalize_scopes(tokens.get("scope"))
        if not has_required_scopes(granted_scopes, COMMAND_PERMISSIONS_OAUTH_SCOPES):
            abort(403)

        discord_user = fetch_discord_user(tokens["access_token"])
        try:
            callback_uid = (
                int(discord_user["id"])
                if isinstance(discord_user, dict) and discord_user.get("id") is not None
                else None
            )
        except (TypeError, ValueError):
            callback_uid = None
        if callback_uid is None or callback_uid != int(expected_uid):
            abort(403)

        prev_sid = session.get("oauth_session_id")
        new_sid = store_oauth_tokens(
            user_id=int(expected_uid),
            access_token=tokens["access_token"],
            refresh_token=tokens.get("refresh_token"),
            scopes=granted_scopes,
            expires_in=tokens.get("expires_in"),
            session_expires_at=session.get("expires_at", time.time() + 3600),
            replace_oauth_session_id=prev_sid if isinstance(prev_sid, str) else None,
        )
        session.pop("access_token", None)
        session["oauth_session_id"] = new_sid
        session["user_level"] = level
        return redirect(url_for("commands_dashboard"))

    if flow["intent"] != "login":
        if is_session_valid():
            abort(403)
        return redirect(url_for("login"))

    if oauth_error or not code or not flow["state_valid"] or not flow["context_valid"]:
        # Expired session, cancelled login, replayed/forged callback, or CSRF
        # attempt — return safely to /login without creating a session.
        return redirect(url_for("login"))

    validate_token_encryption_config()
    tokens = exchange_code(code)
    if not tokens or not isinstance(tokens.get("access_token"), str) or not tokens["access_token"].strip():
        return redirect(url_for("login"))
    user = fetch_discord_user(tokens["access_token"])
    if not isinstance(user, dict) or user.get("id") is None:
        return redirect(url_for("login"))
    try:
        login_uid = int(user["id"])
    except (TypeError, ValueError):
        return redirect(url_for("login"))

    prev_sid = session.get("oauth_session_id")
    prev_uid = current_user_id()
    if prev_sid and prev_uid:
        delete_oauth_token(prev_sid, prev_uid)

    create_session(user, remember_me=flow["remember"])
    granted_scopes = normalize_scopes(tokens.get("scope"), fallback=DEFAULT_OAUTH_SCOPES)
    oauth_sid = store_oauth_tokens(
        user_id=login_uid,
        access_token=tokens["access_token"],
        refresh_token=tokens.get("refresh_token"),
        scopes=granted_scopes,
        expires_in=tokens.get("expires_in"),
        session_expires_at=session["expires_at"],
    )
    session["oauth_session_id"] = oauth_sid
    return redirect(url_for("server_select"))


@app.route("/logout")
def logout():
    clear_session()
    return redirect(url_for("login"))


# ── Local review login (Phase 5 — manual browser check) ─────────────
# OFF by default: unless DASHBOARD_DEMO_LOGIN=1 is set, this route is a
# 404 and production/staging behavior is untouched. With the flag set
# (local preview only) it creates exactly the session the OAuth
# callback would, for a fixed demo identity — Discord OAuth cannot
# complete inside the sandboxed preview, and the user asked for a real
# browser walkthrough of the minigames UI. Pair the flag with
# OWNER_ID=<demo user id> so the demo user gets the same guild-blind
# developer bypass the trusted owner gets (no dashboard_users row).
@app.route("/demo-login")
def demo_login():
    if os.getenv("DASHBOARD_DEMO_LOGIN") != "1":
        abort(404)
    user_id = int(os.getenv("DASHBOARD_DEMO_USER_ID", "900000000000000001"))
    create_session({
        "id": user_id,
        "username": os.getenv("DASHBOARD_DEMO_USER_NAME", "Reviewer"),
        "avatar": None,
    })
    set_session_guild(int(os.getenv("DASHBOARD_DEMO_GUILD_ID",
                                    "900000000000000001")))
    return redirect(url_for("index"))


# ── Server select ──────────────────────────────────────────────────────────────

@app.route("/server-select")
@login_required
def server_select():
    access_token = get_session_discovery_token()
    guilds       = fetch_discord_guilds(access_token) if access_token else []

    async def get_accessible_guilds():
        user_id = current_user_id()

        # Developer bypass — every guild the BOT is currently in, not
        # just guilds the logged-in developer personally belongs to
        # on Discord. fetch_discord_guilds() above is scoped to the
        # LOGGED-IN USER's own OAuth membership, which would
        # otherwise hide any server the developer isn't personally a
        # member of even though their bypass access covers it.
        # Checked before the "no guilds" early return below, since an
        # empty personal guild list shouldn't short-circuit this.
        if is_trusted_super_admin(user_id):
            from dashboard.auth import fetch_bot_guilds_full_async
            bot_guilds = await fetch_bot_guilds_full_async()
            return [{
                "id":    int(g["id"]),
                "name":  g.get("name", "Unknown Server"),
                "icon":  g.get("icon"),
                "level": LEVEL_OWNER,
            } for g in bot_guilds]

        if not guilds:
            return []
        accessible = []
        async with aiosqlite.connect(DB_PATH) as db:
            for gid in [int(g["id"]) for g in guilds]:
                cursor = await db.execute("""
                    SELECT permission_level FROM dashboard_users
                    WHERE guild_id = ? AND user_id = ? AND enabled = 1
                """, (gid, user_id))
                row = await cursor.fetchone()
                if row:
                    guild_data = next(
                        (g for g in guilds if int(g["id"]) == gid), None)
                    if guild_data:
                        accessible.append({
                            "id":    gid,
                            "name":  guild_data["name"],
                            "icon":  guild_data.get("icon"),
                            "level": row[0],
                        })
        return accessible

    accessible = run_async(get_accessible_guilds())
    return render_template("server_select.html",
                           user=current_user(), guilds=accessible)


@app.route("/select-guild/<int:guild_id>", methods=["GET", "POST"])
@login_required
def select_guild(guild_id: int):
    if not 0 < guild_id <= 2**63 - 1:
        abort(400)

    if request.method == "POST":
        import secrets
        token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
        expected = session.get("csrf_token", "")
        if not token or not expected or not secrets.compare_digest(token.encode(), expected.encode()):
            abort(403)

    user_id = current_user_id()

    # Persisted grants go through the shared resolver so a stale former-owner
    # row (guild-owner-sync provenance) is not honoured here either.
    from utils.permissions import get_user_permission_level
    level = run_async(get_user_permission_level(guild_id, user_id))

    # Developer bypass — never writes a dashboard_users row, so the
    # developer never appears in Current Access. bot_is_in_guild is
    # still checked so a guessed/typo'd guild_id the bot isn't
    # actually in still 403s instead of silently "succeeding".
    if not level and is_trusted_super_admin(user_id):
        from dashboard.auth import bot_is_in_guild
        if bot_is_in_guild(guild_id):
            level = LEVEL_OWNER

    if not level:
        abort(403)

    # Preserve old links (<noscript>, bookmarks), but never mutate the active
    # guild on a safe GET/HEAD request: require an explicit CSRF-protected POST.
    if request.method in ("GET", "HEAD"):
        ctx = get_current_user_context()
        curr_gid = session.get("guild_id")
        guild_map = session.get("guild_name_map", {})
        return render_template(
            "context_switch.html",
            target_guild_id=guild_id,
            target_guild_name=guild_map.get(str(guild_id), str(guild_id)),
            current_guild_id=curr_gid,
            current_guild_name=(ctx.get("guild_name") or str(curr_gid)) if curr_gid else None,
            next_url="",
            switch_confirmation=True,
            **ctx,
        )

    clear_pending_oauth_flow()
    set_session_guild(guild_id)
    session["user_level"] = level

    access_token = get_session_discovery_token()
    guild_name = ""
    if access_token:
        guilds = fetch_discord_guilds(access_token)
        gdata  = next((g for g in guilds if int(g["id"]) == guild_id), None)
        if gdata:
            guild_name = gdata.get("name", "")
    if not guild_name:
        from dashboard.auth import fetch_bot_guilds_full
        bot_guilds = fetch_bot_guilds_full()
        bgdata = next((g for g in bot_guilds if int(g["id"]) == guild_id), None)
        if bgdata:
            guild_name = bgdata.get("name", "")

    session["guild_name"] = guild_name or f"Server {guild_id}"
    guild_map = session.get("guild_name_map", {})
    guild_map[str(guild_id)] = session["guild_name"]
    session["guild_name_map"] = guild_map

    # Open-redirect safe return destination (POST form only)
    next_url = request.form.get("next", "") if request.method == "POST" else ""
    if (next_url.startswith("/") and not next_url.startswith("//")
            and "\\" not in next_url and not any(ord(c) < 32 or ord(c) == 127 for c in next_url)):
        return redirect(next_url)

    return redirect(url_for("index"))


# ── Phase 0 Extension — Server Permission Gating (Sapphire-style) ──────────

@app.route("/api/user/servers")
@login_required
def api_user_servers():
    from dashboard.auth import (
        guild_permissions_can_manage_server, fetch_bot_guilds_full,
    )

    user_id = current_user_id()
    access_token = get_session_discovery_token()
    user_guilds = fetch_discord_guilds(access_token) if access_token else []
    bot_guilds_list = fetch_bot_guilds_full()
    bot_complete = bool(getattr(bot_guilds_list, "complete", True))
    bot_ok = bool(getattr(bot_guilds_list, "ok", True) and bot_complete)
    user_complete = bool(getattr(user_guilds, "complete", True)) if access_token else False
    user_ok = bool(getattr(user_guilds, "ok", True) and user_complete) if access_token else False
    bot_guilds = {int(g["id"]): g for g in bot_guilds_list}

    # Fetch explicit user grants from database
    async def get_grants():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT guild_id, permission_level FROM dashboard_users
                WHERE user_id = ? AND enabled = 1
            """, (user_id,))
            return {row[0]: row[1] for row in await cursor.fetchall()}

    db_grants = run_async(get_grants())
    super_admin = is_trusted_super_admin(user_id)
    # Blocklist (utils/guild_blocklist.py): badge the UI can show per server.
    # Purely informational here — enforcement lives in on_guild_join/run_sweep.
    from database import TRUSTED_DISCORD_IDS
    can_remove_bot = bool(user_id is not None and int(user_id) in TRUSTED_DISCORD_IDS)
    try:
        from utils.guild_blocklist import list_blocked_guilds
        blocked_ids = {r["guild_id"] for r in run_async(list_blocked_guilds())}
    except Exception as exc:
        print(f"[API] blocked_guilds lookup failed for /api/user/servers: {type(exc).__name__}")
        blocked_ids = set()

    guild_dict = {}

    # 1. Process user's Discord guilds
    for g in user_guilds:
        gid = int(g["id"])
        can_manage = guild_permissions_can_manage_server(g.get("permissions"))
        is_bot = gid in bot_guilds
        if is_bot:
            bot_status = "installed"
            is_bot_field = True
        elif bot_ok:
            bot_status = "absent"
            is_bot_field = False
        else:
            bot_status = "indeterminate"
            is_bot_field = None
        grant = db_grants.get(gid) or (LEVEL_OWNER if super_admin and is_bot else None)

        if grant or can_manage:
            bdata = bot_guilds.get(gid)
            guild_dict[gid] = {
                "id": gid,
                "id_str": str(gid),
                "name": (bdata or g).get("name", "Unknown Server"),
                "icon": (bdata or g).get("icon"),
                "is_bot_member": is_bot_field,
                "bot_membership_status": bot_status,
                "can_manage": can_manage,
                "has_dashboard_access": grant is not None,
                "permission_level": grant,
                "is_owner": bool(g.get("owner", False)),
                "blocked": gid in blocked_ids,
            }

    # 2. If super-admin or has grants in bot guilds not in user_guilds list
    for gid, bdata in bot_guilds.items():
        if gid not in guild_dict:
            grant = db_grants.get(gid) or (LEVEL_OWNER if super_admin else None)
            if grant:
                guild_dict[gid] = {
                    "id": gid,
                    "id_str": str(gid),
                    "name": bdata.get("name", "Unknown Server"),
                    "icon": bdata.get("icon"),
                    "is_bot_member": True,
                    "bot_membership_status": "installed",
                    "can_manage": False,
                    "has_dashboard_access": True,
                    "permission_level": grant,
                    "is_owner": False,
                    "blocked": gid in blocked_ids,
                }

    # 3. Include any lingering DB grants for servers not present in OAuth or bot lists
    session_name_map = session.get("guild_name_map", {})
    for gid, grant in db_grants.items():
        if gid not in guild_dict:
            guild_dict[gid] = {
                "id": gid,
                "id_str": str(gid),
                "name": session_name_map.get(str(gid)) or f"Server {gid}",
                "icon": None,
                "is_bot_member": False if bot_ok else None,
                "bot_membership_status": "absent" if bot_ok else "indeterminate",
                "can_manage": False,
                "has_dashboard_access": True,
                "permission_level": grant,
                "is_owner": False,
                "blocked": gid in blocked_ids,
            }

    # 4. Categorize — never downgrade granted servers to "dangling" or
    # manageable servers to "invite" when bot discovery failed or was truncated.
    servers = []
    for gid, s in guild_dict.items():
        if s["is_bot_member"] is True:
            s["category"] = "active" if s["has_dashboard_access"] else "access_required"
        elif not bot_ok:
            s["category"] = "active" if s["has_dashboard_access"] else "indeterminate"
        elif s["has_dashboard_access"] and not s["is_bot_member"]:
            s["category"] = "dangling"
        elif s["can_manage"] and not s["is_bot_member"]:
            s["category"] = "invite"
        else:
            s["category"] = "access_required"
        servers.append(s)

    # Cache name map in session for fast lookup
    guild_map = dict(session_name_map)
    for s in servers:
        guild_map[str(s["id"])] = s["name"]
    session["guild_name_map"] = guild_map

    category_order = {"active": 0, "invite": 1, "dangling": 2, "access_required": 3, "indeterminate": 4}
    servers.sort(key=lambda s: (category_order.get(s["category"], 99), s["name"].lower()))
    return jsonify({
        "servers": servers,
        "degraded": not (bot_ok and user_ok),
        "bot_discovery_status": getattr(bot_guilds_list, "status", "ok"),
        "bot_discovery_complete": bot_complete,
        "user_discovery_status": getattr(user_guilds, "status", "ok") if access_token else "missing_token",
        "user_discovery_complete": user_complete,
        "can_remove_bot": can_remove_bot,
    })


@app.route("/api/invite-bot/<int:guild_id>")
@login_required
def api_invite_bot(guild_id: int):
    if not 0 < guild_id <= 2**63 - 1:
        abort(400)
    # Blocklisted guilds must not be re-invited through the dashboard either;
    # the gateway-side on_guild_join check is the real enforcement.
    try:
        from utils.guild_blocklist import is_guild_blocked
        blocked = run_async(is_guild_blocked(guild_id))
    except Exception as exc:
        print(f"[API] blocked_guilds lookup failed for invite-bot {guild_id}: {type(exc).__name__}")
        blocked = False
    if blocked:
        return jsonify({
            "success": False,
            "blocked": True,
            "error": "This server is on the bot's blocklist; Nero cannot join it.",
        }), 403
    from dashboard.auth import get_bot_invite_url
    return jsonify({"url": get_bot_invite_url(guild_id)})


# ── Overview ───────────────────────────────────────────────────────────────────

@app.route("/")
@require_page("overview")
def index():
    guild_id = get_session_guild_id()

    async def get_stats():
        async with aiosqlite.connect(DB_PATH) as db:
            from utils.mvp_engine import active_scores
            mvp_count = await active_scores(db, guild_id, count_only=True)
            member_count = (await (await db.execute(
                "SELECT COUNT(*) FROM levels WHERE guild_id=?",
                (guild_id,))).fetchone())[0]
            open_tickets = (await (await db.execute(
                "SELECT COUNT(*) FROM tickets WHERE guild_id=? AND status='open'",
                (guild_id,))).fetchone())[0]
            warn_count   = (await (await db.execute(
                "SELECT COUNT(*) FROM warnings WHERE guild_id=?",
                (guild_id,))).fetchone())[0]
            hb_row       = await (await db.execute(
                "SELECT last_heartbeat FROM bot_status WHERE id = 1",
            )).fetchone()
        return {
            "mvp_count":       mvp_count,
            "member_count":    member_count,
            "open_tickets":    open_tickets,
            "warn_count":      warn_count,
            "last_heartbeat":  hb_row[0] if hb_row else None,
        }

    stats = run_async(get_stats())

    # Bot liveness for the status card — the same "last beat < 90s" rule
    # as /health (general/health.html). This card used to be hardcoded
    # "Online" (always green), so a stale heartbeat was invisible from
    # the overview. Same parse as the /health route.
    import datetime as _dt
    last_hb_raw = stats.pop("last_heartbeat", None)
    is_online = False
    if last_hb_raw:
        try:
            last_hb = _dt.datetime.fromisoformat(
                str(last_hb_raw).replace("Z", "+00:00"))
            is_online = (
                _dt.datetime.now(_dt.timezone.utc) - last_hb
            ).total_seconds() < 90
        except Exception:
            is_online = False

    ctx   = get_current_user_context()
    return render("general/overview.html", stats=stats, is_online=is_online,
                  **ctx)


# ── Members ────────────────────────────────────────────────────────────────────

@app.route("/members")
@require_page("members_view")
def members():
    guild_id = get_session_guild_id()

    async def get_members():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT l.user_id, l.xp, l.level,
                       COALESCE(e.balance, 0) AS coins,
                       COALESCE(e.diamonds, 0) AS diamonds
                FROM levels l
                LEFT JOIN economy e
                  ON l.user_id = e.user_id AND l.guild_id = e.guild_id
                WHERE l.guild_id = ?
                ORDER BY l.xp DESC LIMIT 100
            """, (guild_id,))
            rows = await cursor.fetchall()
        return [{"user_id": r[0], "xp": r[1],
                 "level": r[2], "coins": r[3], "diamonds": r[4]} for r in rows]

    member_list = run_async(get_members())

    async def resolve():
        from utils.discord_user_cache import resolve_users
        ids = [m["user_id"] for m in member_list]
        if not ids:
            return {}
        return await resolve_users(guild_id, ids)

    user_map = run_async(resolve())
    ctx      = get_current_user_context()
    return render("general/members.html", members=member_list,
                  user_map=user_map, **ctx)


@app.route("/members/<int:user_id>")
@require_page("members_view")
def member_profile(user_id: int):
    guild_id = get_session_guild_id()

    async def get_profile():
        async with aiosqlite.connect(DB_PATH) as db:
            lc        = await db.execute(
                "SELECT xp, level, prestige FROM levels WHERE guild_id=? AND user_id=?",
                (guild_id, user_id))
            level_row = await lc.fetchone()

            ec       = await db.execute(
                "SELECT balance, diamonds FROM economy WHERE guild_id=? AND user_id=?",
                (guild_id, user_id))
            econ_row = await ec.fetchone()

            wc = await db.execute("""
                SELECT reason, timestamp, moderator_display_name
                FROM warnings
                WHERE guild_id=? AND user_id=?
                ORDER BY timestamp DESC LIMIT 10
            """, (guild_id, user_id))
            warnings = await wc.fetchall()

            mc = await db.execute("""
                SELECT action, reason, moderator_display_name,
                       created_at, source
                FROM moderation_logs
                WHERE guild_id=? AND user_id=? AND deleted=0
                ORDER BY created_at DESC LIMIT 10
            """, (guild_id, user_id))
            mod_logs = await mc.fetchall()

            pc = await db.execute("""
                SELECT item_name, price_paid, purchased_at
                FROM purchase_history
                WHERE guild_id=? AND user_id=?
                ORDER BY purchased_at DESC LIMIT 10
            """, (guild_id, user_id))
            purchases = await pc.fetchall()

        permanent_prestige = (int(level_row[2]) if level_row and level_row[2] else 0)
        # Clamp legacy levels.prestige (old unbounded reset mechanic) to the
        # max permanent tier of V for display only; the row is never rewritten.
        permanent_prestige = int(min(max(permanent_prestige, 0), 5))
        return {
            "xp":       level_row[0] if level_row else 0,
            "level":    level_row[1] if level_row else 0,
            "coins":    econ_row[0]  if econ_row  else 0,
            "diamonds": econ_row[1]  if econ_row  else 0,
            "prestige": permanent_prestige,
            "warnings": warnings,
            "mod_logs": mod_logs,
            "purchases": purchases,
        }

    profile = run_async(get_profile())

    async def resolve():
        from utils.discord_user_cache import resolve_users
        return await resolve_users(guild_id, [user_id])

    user_map = run_async(resolve())
    ctx      = get_current_user_context()
    return render("general/member_profile.html",
                  profile=profile, member_id=user_id, user_map=user_map, **ctx)


# ── Audit log ──────────────────────────────────────────────────────────────────

@app.route("/audit-log")
@require_page("audit_log")
def audit_log():
    guild_id = get_session_guild_id()

    async def get_logs():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, user_id, user_display_name, target_id,
                       target_name, action, details, page, created_at
                FROM audit_log
                WHERE guild_id = ?
                ORDER BY created_at DESC LIMIT 200
            """, (guild_id,))
            return await cursor.fetchall()

    logs = run_async(get_logs())
    ctx  = get_current_user_context()
    return render("general/auditlog.html", logs=logs, **ctx)


# ── Reports (P1 #16) ────────────────────────────────────────────────────────

@app.route("/reports")
@require_page("reports")
def reports():
    guild_id = get_session_guild_id()
    status   = request.args.get("status", "open")

    async def get_data():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, reporter_name, reported_user_name, reason,
                       message_jump_url, status, created_at, resolved_by_name
                FROM reports
                WHERE guild_id = ? AND status = ?
                ORDER BY created_at DESC LIMIT 100
            """, (guild_id, status))
            rows = await cursor.fetchall()

            counts_cur = await db.execute("""
                SELECT status, COUNT(*) FROM reports
                WHERE guild_id = ? GROUP BY status
            """, (guild_id,))
            counts_rows = await counts_cur.fetchall()

            config_cur = await db.execute(
                "SELECT enabled, report_channel_id, staff_role_id "
                "FROM report_config WHERE guild_id = ?", (guild_id,))
            config_row = await config_cur.fetchone()

        counts = {row[0]: row[1] for row in counts_rows}
        return rows, counts, config_row

    reports_list, counts, config_row = run_async(get_data())
    config = {
        "enabled": bool(config_row[0]) if config_row else False,
        "report_channel_id": config_row[1] if config_row else None,
        "staff_role_id": config_row[2] if config_row else None,
    }
    ctx = get_current_user_context()
    return render(
        "general/reports.html",
        reports=reports_list, status=status, counts=counts,
        config=config, **ctx)


# ── Health (P1 #17) ─────────────────────────────────────────────────────────

@app.route("/health")
@require_page("health")
def health():
    async def get_status():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT * FROM bot_status WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return dict(zip([d[0] for d in cursor.description], row))
        return None

    row = run_async(get_status())

    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)

    def _parse(ts):
        if not ts:
            return None
        try:
            return _dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except Exception:
            return None

    last_hb  = _parse(row.get("last_heartbeat")) if row else None
    started  = _parse(row.get("started_at")) if row else None
    seconds_since_hb = (now - last_hb).total_seconds() if last_hb else None

    is_online = seconds_since_hb is not None and seconds_since_hb < 90

    uptime_str = "Unknown"
    if started:
        delta = now - started
        days, rem = divmod(int(delta.total_seconds()), 86400)
        hours, rem = divmod(rem, 3600)
        minutes, _ = divmod(rem, 60)
        parts = []
        if days: parts.append(f"{days}d")
        if hours: parts.append(f"{hours}h")
        parts.append(f"{minutes}m")
        uptime_str = " ".join(parts)

    loaded_cogs = json.loads(row.get("loaded_cogs") or "[]") if row else []
    failed_cogs = json.loads(row.get("failed_cogs") or "[]") if row else []

    db_size_bytes = None
    db_exists     = os.path.exists(DB_PATH)
    if db_exists:
        try:
            db_size_bytes = os.path.getsize(DB_PATH)
        except OSError:
            db_size_bytes = None

    ctx = get_current_user_context()
    return render(
        "general/health.html",
        row=row,
        is_online=is_online,
        seconds_since_hb=seconds_since_hb,
        uptime_str=uptime_str,
        loaded_cogs=loaded_cogs,
        failed_cogs=failed_cogs,
        db_path=DB_PATH,
        db_exists=db_exists,
        db_size_bytes=db_size_bytes,
        **ctx)


# ── Moderation ─────────────────────────────────────────────────────────────────

@app.route("/moderation")
@require_page("moderation_view")
def moderation():
    guild_id = get_session_guild_id()
    valid_tabs = {"logs", "punishments", "warnings", "thresholds"}
    tab      = request.args.get("tab", "logs")
    if tab not in valid_tabs:
        tab = "logs"
    page     = int(request.args.get("page", 1))
    per_page = 50

    async def get_data():
        async with aiosqlite.connect(DB_PATH) as db:
            action_filter = request.args.get("action", "")
            mod_filter    = request.args.get("moderator", "")
            search        = request.args.get("search", "")
            date_from     = request.args.get("date_from", "")
            date_to       = request.args.get("date_to", "")

            where  = ["guild_id = ?", "deleted = 0"]
            params = [guild_id]
            if action_filter:
                where.append("action = ?"); params.append(action_filter)
            if mod_filter:
                where.append("moderator_id = ?"); params.append(int(mod_filter))
            if search:
                where.append(
                    "(user_display_name LIKE ? OR CAST(user_id AS TEXT) LIKE ?)")
                params += [f"%{search}%", f"%{search}%"]
            if date_from:
                where.append("created_at >= ?"); params.append(date_from)
            if date_to:
                where.append("created_at <= ?"); params.append(date_to + " 23:59:59")

            where_sql = " AND ".join(where)

            total = (await (await db.execute(
                f"SELECT COUNT(*) FROM moderation_logs WHERE {where_sql}",
                params)).fetchone())[0]

            log_cur = await db.execute(f"""
                SELECT id, user_id, user_display_name, user_avatar_url,
                       moderator_id, moderator_display_name,
                       action, reason, source, evidence_url, created_at
                FROM moderation_logs
                WHERE {where_sql}
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
            """, params + [per_page, (page - 1) * per_page])
            logs = await log_cur.fetchall()

            try:
                active_cur = await db.execute("""
                    SELECT id, user_id, user_display_name, action, reason,
                           expires_at, moderator_display_name
                    FROM moderation_logs
                    WHERE guild_id=? AND deleted=0
                      AND action IN ('timeout','temp_ban')
                      AND (expires_at IS NULL OR expires_at > datetime('now'))
                    ORDER BY created_at DESC
                """, (guild_id,))
                active_punishments = await active_cur.fetchall()
            except Exception:
                active_punishments = []

            warn_cur = await db.execute("""
                SELECT user_id, user_display_name,
                       COUNT(*) as warn_count,
                       MAX(reason) as last_reason,
                       MAX(timestamp) as last_warn
                FROM warnings WHERE guild_id=?
                GROUP BY user_id ORDER BY warn_count DESC LIMIT 50
            """, (guild_id,))
            active_warnings = await warn_cur.fetchall()

            thresh_cur = await db.execute("""
                SELECT id, warn_count, action, duration_minutes,
                       role_id, enabled
                FROM warning_thresholds WHERE guild_id=?
                ORDER BY warn_count ASC
            """, (guild_id,))
            thresholds = await thresh_cur.fetchall()

            ae_cur = await db.execute("""
                SELECT value FROM guild_settings_kv
                WHERE guild_id=? AND key='auto_escalation_enabled'
            """, (guild_id,))
            ae_row          = await ae_cur.fetchone()
            auto_escalation = ae_row[0] if ae_row else "1"

            act_cur = await db.execute("""
                SELECT DISTINCT action FROM moderation_logs
                WHERE guild_id=? AND deleted=0
            """, (guild_id,))
            distinct_actions = [r[0] for r in await act_cur.fetchall()]

        return {
            "logs": logs, "total": total,
            "page": page, "per_page": per_page,
            "total_pages": math.ceil(total / per_page) if total else 1,
            "active_punishments": active_punishments,
            "active_warnings":    active_warnings,
            "thresholds":         thresholds,
            "auto_escalation":    auto_escalation,
            "distinct_actions":   distinct_actions,
        }

    data = run_async(get_data())
    ctx  = get_current_user_context()
    return render("manage/moderation.html", tab=tab, **data, **ctx)


# ── Tickets ────────────────────────────────────────────────────────────────────

@app.route("/tickets")
@require_page("tickets")
def tickets():
    guild_id = get_session_guild_id()
    tab      = request.args.get("tab", "general")

    async def get_data():
        async with aiosqlite.connect(DB_PATH) as db:
            try:
                gs_cur = await db.execute(
                    "SELECT * FROM ticket_settings WHERE guild_id=?", (guild_id,))
                gs_row  = await gs_cur.fetchone()
                general = dict(zip(
                    [d[0] for d in gs_cur.description], gs_row)) if gs_row else {}
            except Exception:
                general = {}

            try:
                cat_cur = await db.execute("""
                    SELECT id, name, emoji, viewer_roles, closer_roles,
                           auto_assign_roles, open_embed, enabled, sort_order
                    FROM ticket_categories WHERE guild_id=? ORDER BY sort_order ASC
                """, (guild_id,))
                categories = await cat_cur.fetchall()
            except Exception:
                categories = []

            try:
                panel_cur = await db.execute("""
                    SELECT id, name, channel_id, embed_data, buttons, created_at
                    FROM ticket_panels WHERE guild_id=? ORDER BY id DESC
                """, (guild_id,))
                panels = await panel_cur.fetchall()
            except Exception:
                panels = []

            try:
                t_cur = await db.execute("""
                    SELECT id, channel_id, user_id, status, category,
                           claimed_by, tags, created_at
                    FROM tickets WHERE guild_id=?
                    ORDER BY created_at DESC LIMIT 100
                """, (guild_id,))
                ticket_list = await t_cur.fetchall()
            except Exception:
                ticket_list = []

            try:
                rating_cur  = await db.execute("""
                    SELECT AVG(rating), COUNT(*) FROM ticket_ratings WHERE guild_id=?
                """, (guild_id,))
                rating_row  = await rating_cur.fetchone()
                avg_rating  = round(rating_row[0], 1) if rating_row and rating_row[0] else None
                rating_count = rating_row[1] if rating_row else 0
            except Exception:
                avg_rating   = None
                rating_count = 0

        return {
            "general":      general,
            "categories":   categories,
            "panels":       panels,
            "tickets":      ticket_list,
            "avg_rating":   avg_rating,
            "rating_count": rating_count,
        }

    data = run_async(get_data())
    tickets = data.get("tickets", [])
    data["ticket_open"]   = sum(1 for t in tickets if t[3] == "open")
    data["ticket_closed"] = sum(1 for t in tickets if t[3] == "closed")
    data["ticket_total"]  = len(tickets)

    async def resolve():
        from utils.discord_user_cache import resolve_users
        ids = [t[2] for t in tickets]
        if not ids:
            return {}
        return await resolve_users(guild_id, ids)

    data["user_map"] = run_async(resolve())
    ctx  = get_current_user_context()
    return render("manage/tickets.html", tab=tab, **data, **ctx)


# ── Embed builder ──────────────────────────────────────────────────────────────

def _bot_identity_for_page(guild_id):
    """
    The bot's name + avatar for a message preview, read from SQLite only.

    Why it exists: the Embed Builder used to fetch /api/botprofile/config
    while initialising, and that route calls Discord live
    (utils/bot_profile.get_live_bot_member — a blocking requests.get with an
    8s timeout). So the composer could not paint until Discord answered, and
    when Discord was slow the page just sat there. The same values the
    dashboard already stores (guild_bot_profile, written by
    /api/botprofile/config) are enough for a FIRST paint; the page refines
    them with one non-blocking call after it is interactive.

    Deliberately no Discord call and no new endpoint: the data rides along
    with the page render, exactly like __CURRENCY__ / __CHECK_ICON__, and
    contains only what every member of the guild can already see (the bot's
    nickname in this guild and its avatar URL). Never raises — a preview is
    not worth failing a page render for.
    """
    if not guild_id:
        return None
    try:
        import sqlite3
        conn = sqlite3.connect(DB_PATH, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT nickname, avatar_url FROM guild_bot_profile WHERE guild_id = ?",
                (guild_id,)).fetchone()
        finally:
            conn.close()
    except Exception as e:
        print(f"[BOTIDENTITY] read failed: {e}")
        return None
    if not row:
        return None
    name, avatar = row[0], row[1]
    if not name and not avatar:
        return None
    return {"name": name or None, "avatar": avatar or None, "source": "stored"}


def _stored_guild_name(guild_id):
    """bot_guilds.name for a page label (SQLite only, never raises).

    Same shape and same reasoning as _bot_identity_for_page: a page label is
    not worth failing a render for, and it must never cost a Discord call.
    """
    if not guild_id:
        return ""
    try:
        import sqlite3
        conn = sqlite3.connect(DB_PATH, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT name FROM bot_guilds WHERE guild_id = ?",
                (guild_id,)).fetchone()
        finally:
            conn.close()
    except Exception as e:
        print(f"[GUILDNAME] read failed: {e}")
        return ""
    return (row[0] or "") if row else ""


@app.route("/embed-builder")
@require_page("embedbuilder")
def embed_builder():
    ctx = get_current_user_context()
    return render("manage/embedbuilder.html",
                  bot_identity=_bot_identity_for_page(ctx.get("guild_id")),
                  **ctx)


# ── Message Builder v2 (phase 1) ───────────────────────────────────────────────
# A SECOND route, next to the frozen one — not a replacement. Phase 1 also has
# no Send: the v2 page edits a normalized MessageDocument, keeps it in a draft
# of its own (a different IndexedDB database than v1's), and renders the
# differential preview. The switch/`?legacy=1` decision belongs to the phase
# that makes v2 the default; until then this route is reachable by URL only and
# nothing links to it.
#
# Same permission key as /embed-builder on purpose: the v2 page edits the same
# kind of content, so it must not widen access. `bot_identity` comes from the
# same helper, so the preview renders the guild's bot identity (name/avatar)
# without any Discord call from the browser.
#
# `limits` is the server's ONE limits table (utils/discord_limits) rendered into
# the page (step 6a, transport L1): the client validates against the very numbers
# the send route enforces, it owns no copy of them, and its boot stays
# network-free. Nothing here reads the database or Discord.
@app.route("/embed-builder/v2")
@require_page("embedbuilder")
def embed_builder_v2():
    ctx = get_current_user_context()
    return render("manage/message_builder.html",
                  bot_identity=_bot_identity_for_page(ctx.get("guild_id")),
                  limits=limits_payload(),
                  **ctx)


# ── Message editor preview build ──────────────────────────────────────────────
# A THIRD route, for review only: the new block-list editor rendered inside
# the real dashboard shell, so it can be judged in the place it will live.
#
# OFF BY DEFAULT, and PUBLIC WHEN ON — both on purpose.
#   * The route is only REGISTERED when NERO_PREVIEW_BUILD=1 (set by
#     scripts/run_preview_server.py). Without the flag it does not exist at all,
#     so the dashboard keeps its invariant "every page is behind a permission
#     check" — the route audit in tests/test_dashboard_developer_gate.py walks
#     url_map and is right to demand that.
#   * When registered it has no @require_page, so the editor can be opened by
#     URL and reviewed without a Discord OAuth round-trip (impossible on a
#     review box). It reads NO database row without a session, renders mock
#     fixtures only, has no send route and writes nothing.
# When the editor becomes the real /embed-builder, this route gains
# require_page("embedbuilder") or is removed (see docs/nero-editor/README.md,
# "Next step").
#
# Signed in or not:
#   * with a session: the real guild id/name (same key the send route will
#     use for drafts), so a reviewer sees their own server label;
#   * without one: a fixed preview guild id/name, so the sidebar, draft
#     namespace and labels still render — and nothing real is read.
#
# What it deliberately does NOT do:
#   * no send route, no database write, no Discord call — the editor keeps its
#     draft in the browser's IndexedDB and renders its preview from the
#     serialized payload (mock fixtures);
#   * it is not in the navigation and nothing links to it, so it cannot be
#     mistaken for the shipped editor while it is under review.
#
# The page module (data-page-module="nero-editor-preview") loads the editor's
# own files and mounts them into a shadow root; see
# dashboard/templates/manage/embed_builder_preview.html for why.
PREVIEW_GUILD_ID = 900000000000000003
PREVIEW_GUILD_NAME = "Nero Preview Server"


if os.getenv("NERO_PREVIEW_BUILD") == "1":
    @app.route("/embed-builder/preview")
    def embed_builder_preview():
        ctx = get_current_user_context()
        if ctx.get("guild_id"):
            # Signed in: prefer the name the session carries, else the stored one.
            ctx["guild_name"] = ctx.get("guild_name") or _stored_guild_name(ctx.get("guild_id"))
        else:
            ctx.update({
                "guild_id": PREVIEW_GUILD_ID,
                "guild_name": PREVIEW_GUILD_NAME,
                "user": {"id": 0, "username": "Preview reviewer", "avatar": None},
                "user_level": "guest",
            })
        return render("manage/embed_builder_preview.html", **ctx)


# ── Reaction roles ─────────────────────────────────────────────────────────────

@app.route("/reaction-roles")
@require_page("reactionroles")
def reaction_roles():
    ctx = get_current_user_context()
    return render("manage/reactionroles.html", **ctx)


# ── Role Replacement ───────────────────────────────────────────────────────────
# Configuration + status surface: this page reads and writes rules and shows
# pending retries / bot-owned reconciliation state. The dashboard never scans
# members directly; the bot process reconciles existing members in bounded batches.

@app.route("/role-replacement")
@require_page("role_replacement")
def role_replacement():
    from utils.role_replacement import (
        get_reconcile_state, list_rules, pending_removals,
    )
    guild_id = get_session_guild_id()
    rules = run_async(list_rules(guild_id))
    pending = run_async(pending_removals(guild_id=guild_id, limit=50))
    reconcile_state = run_async(get_reconcile_state(guild_id))
    ctx = get_current_user_context()
    return render("manage/role_replacement.html", rules=rules,
                  pending=pending, reconcile_state=reconcile_state, **ctx)


# ── Triggers ───────────────────────────────────────────────────────────────────

@app.route("/triggers")
@require_page("triggers")
def triggers():
    guild_id = get_session_guild_id()

    async def get_triggers():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, trigger_words, response_type, match_type, enabled
                FROM triggers WHERE guild_id=?
                ORDER BY id DESC
            """, (guild_id,))
            return await cursor.fetchall()

    trigger_list = run_async(get_triggers())
    ctx          = get_current_user_context()
    return render("manage/triggers.html", triggers=trigger_list, **ctx)


# ── Custom commands ────────────────────────────────────────────────────────────

@app.route("/custom-commands")
@require_page("customcommands")
def custom_commands():
    guild_id = get_session_guild_id()

    async def get_commands():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, trigger, actions, enabled, created_at
                FROM custom_commands WHERE guild_id=?
                ORDER BY id DESC
            """, (guild_id,))
            return await cursor.fetchall()

    cmds = run_async(get_commands())
    ctx  = get_current_user_context()
    return render("manage/customcommands.html", commands=cmds, **ctx)


# ── MVP ────────────────────────────────────────────────────────────────────────

@app.route("/mvp")
@require_page("mvp")
def mvp():
    from utils.mvp_engine import active_scores
    from utils.timezone import utc_to_cairo_display
    guild_id = get_session_guild_id()

    async def get_data():
        async with aiosqlite.connect(DB_PATH) as db:
            scores = await active_scores(db, guild_id)
            hist_cursor = await db.execute("""
                SELECT h.user_id, h.user_display_name, COALESCE(s.total_score, h.score),
                       h.cycle_start, h.cycle_end, h.rank, p.coins_credited
                FROM mvp_history h
                LEFT JOIN mvp_cycle_scores s ON s.guild_id=h.guild_id
                    AND s.cycle_start=h.cycle_start AND s.user_id=h.user_id
                LEFT JOIN mvp_payouts p ON p.guild_id=h.guild_id AND p.cycle_end=h.cycle_end
                    AND p.rank=h.rank AND p.user_id=h.user_id
                WHERE h.guild_id=?
                ORDER BY h.cycle_end DESC, h.rank, h.id LIMIT 20
            """, (guild_id,))
            history = await hist_cursor.fetchall()
        return scores, history

    scores, history = run_async(get_data())

    async def resolve():
        from utils.discord_user_cache import resolve_users
        ids = [s[0] for s in scores]
        if not ids:
            return {}
        return await resolve_users(guild_id, ids)

    user_map = run_async(resolve())
    ctx      = get_current_user_context()
    return render("systems/mvp.html", scores=scores, history=history,
                  user_map=user_map, cairo_time=utc_to_cairo_display, **ctx)


# ── Leveling ───────────────────────────────────────────────────────────────────

@app.route("/leveling")
@require_page("leveling")
def leveling():
    guild_id = get_session_guild_id()

    # Finalized Prestige: legacy levels.prestige above the permanent max is
    # treated as V for ranking/badge display (never rewritten).
    from utils.prestige import MAX_PERMANENT_TIER

    async def get_data():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT user_id, xp, level, prestige FROM levels
                WHERE guild_id=?
                ORDER BY MIN(prestige, ?) DESC, xp DESC LIMIT 50
            """, (guild_id, MAX_PERMANENT_TIER))
            levels = await cursor.fetchall()
            # Clamp the prestige column for rendering (sort above is already
            # clamped; this makes the badge show V for a legacy >5 value).
            levels = [(l[0], l[1], l[2], min(l[3] or 0, MAX_PERMANENT_TIER))
                      for l in levels]
            rewards_cursor = await db.execute("""
                SELECT id, level, role_id, audience FROM leveling_rewards
                WHERE guild_id=? ORDER BY level ASC
            """, (guild_id,))
            rewards = await rewards_cursor.fetchall()
        return levels, rewards

    levels, rewards = run_async(get_data())

    async def resolve():
        from utils.discord_user_cache import resolve_users
        ids = [l[0] for l in levels]
        if not ids:
            return {}
        return await resolve_users(guild_id, ids)

    user_map = run_async(resolve())
    ctx      = get_current_user_context()
    return render("systems/leveling.html", levels=levels, rewards=rewards,
                  user_map=user_map, **ctx)


# ── Economy ────────────────────────────────────────────────────────────────────

@app.route("/economy")
@require_page("economy")
def economy():
    guild_id = get_session_guild_id()

    async def get_data():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT user_id, balance FROM economy
                WHERE guild_id=? ORDER BY balance DESC LIMIT 50
            """, (guild_id,))
            balances = await cursor.fetchall()

            dcursor = await db.execute("""
                SELECT user_id, diamonds FROM economy
                WHERE guild_id=? AND diamonds > 0
                ORDER BY diamonds DESC LIMIT 50
            """, (guild_id,))
            diamonds = await dcursor.fetchall()

            rcursor = await db.execute(
                "SELECT diamond_exchange_rate FROM guild_settings WHERE guild_id=?",
                (guild_id,))
            rrow = await rcursor.fetchone()
        return balances, diamonds, (rrow[0] if rrow and rrow[0] else 500)

    balances, diamonds, exchange_rate = run_async(get_data())

    # Currency display config is rendered server-side so the page never
    # flashes the default 🪙/💎 before the fetch below fills in the real
    # values — and so this page reads from the same resolver every other
    # surface uses, rather than keeping its own copy of the names.
    async def get_currency():
        from utils.currency import (
            get_currency_config, get_currency_config_raw,
        )
        from dashboard.utils.currency_ctx import defaults_flat
        return {
            "resolved": await get_currency_config(guild_id),
            "raw": await get_currency_config_raw(guild_id),
            "defaults": defaults_flat(),
        }

    _cur = run_async(get_currency())
    currency = _cur["resolved"]

    async def resolve():
        from utils.discord_user_cache import resolve_users
        ids = {r[0] for r in balances} | {r[0] for r in diamonds}
        if not ids:
            return {}
        return await resolve_users(guild_id, list(ids))

    user_map = run_async(resolve())
    ctx = get_current_user_context()
    return render("systems/economy.html",
                  balances=balances, diamonds=diamonds,
                  exchange_rate=exchange_rate,
                  currency=currency,
                  currency_raw=_cur["raw"],
                  currency_defaults=_cur["defaults"],
                  user_map=user_map, **ctx)


# ── Shop ───────────────────────────────────────────────────────────────────────

@app.route("/shop")
@require_page("shop")
def shop():
    guild_id = get_session_guild_id()

    # `option_of_id` is served to the page so the Add form can offer a parent
    # selector (child options are created here, in the dashboard) and so the
    # table can show the parent/child relationship. It is the LAST column and
    # is sliced off before the row tuples reach the template, which keeps the
    # existing template column indices intact.
    async def get_items():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, name, description, price, type,
                       role_id, duration_hours, featured, enabled,
                       price_diamonds, prestige_tier, option_of_id
                FROM shop_items WHERE guild_id=?
                ORDER BY featured DESC, created_at DESC
            """, (guild_id,))
            return await cursor.fetchall()

    items = run_async(get_items())
    ctx   = get_current_user_context()
    item_names = {row[0]: row[1] for row in items}
    # Only ROOT products may be a parent: option_of_id is one level deep, and
    # the API rejects option-of-option chains.
    option_parents = sorted(
        ((row[0], row[1]) for row in items if row[-1] is None),
        key=lambda pair: (pair[1] or "").lower())
    active_child_count = sum(1 for row in items if row[-1] is not None)
    # VI keeps its own boosting-specific duration text (free_vi_ids), while the
    # PRICE cell reads Free for any zero-charge listing: VI, or a normal item
    # whose explicit coin price is 0 with no diamond price.
    # `row[10]` — NOT `row[-1]`: option_of_id is appended after prestige_tier,
    # so the negative index would silently compare the option link against the
    # VI tier and match nothing (killing the Free flag and the boosting
    # duration text for every VI listing).
    free_vi_ids = {row[0] for row in items if row[4] == "prestige" and row[10] == 6}
    free_item_ids = {row[0] for row in items
                     if row[0] in free_vi_ids or (not row[9] and row[3] == 0)}
    # The FULL row is handed over (option_of_id included, index 11) so the
    # fallback table can render the Parent column before htmx swaps in the
    # authoritative /api/shop/items partial. Template indices 0..11 are stable.
    return render("systems/shop.html", items=[tuple(row) for row in items],
                  free_vi_ids=free_vi_ids, free_item_ids=free_item_ids,
                  option_parents=option_parents,
                  option_parent_names=item_names,
                  active_child_count=active_child_count, **ctx)


# Region A of the Shop Designer is a separate, read-only catalog workspace.
# Reuse the existing Shop Publisher owner permission; this route introduces
# no catalog writes, persistence, preview, action, or purchase behavior.
@app.route("/shop-designer")
@require_page("shoppublisher")
def shop_designer():
    return render("manage/shopdesigner.html",
                  limits=limits_payload(),
                  **get_current_user_context())


# ── Events ─────────────────────────────────────────────────────────────────────

@app.route("/events")
@require_page("events")
def events():
    guild_id = get_session_guild_id()

    async def get_events():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, title, type, reward_type, reward_value,
                       max_winners, enabled, created_at
                FROM events WHERE guild_id=?
                ORDER BY created_at DESC
            """, (guild_id,))
            return await cursor.fetchall()

    event_list = run_async(get_events())
    ctx        = get_current_user_context()
    return render("systems/events.html", events=event_list, **ctx)


# ── Minigames v2 (Phase 4) ──────────────────────────────────────────────────
#
# The page is CLIENT-DATA-DRIVEN: it renders an empty shell and the
# vanilla JS below loads everything through the /api/minigames/*
# endpoints (dashboard/api/minigames.py) — same pattern as the other
# systems pages (no server-side prefetch, tabs never reload). The v1
# tier-based prefetch (cogs.minigames.get_tiers) is retired with the
# v1 API.
#
# Two pages, one permission key:
#   /minigames          — Config / Categories & Templates / History
#   /minigames/builder  — the single-page game builder; ?template_id=
#                         opens an existing template, ?category_id=
#                         pre-fills the Spawn Settings category.

@app.route("/minigames")
@require_page("minigames")
def minigames_page():
    ctx = get_current_user_context()
    return render("systems/minigames.html", **ctx)


@app.route("/minigames/builder")
@require_page("minigames")
def minigame_builder_page():
    ctx = get_current_user_context()
    template_id = request.args.get("template_id")
    category_id = request.args.get("category_id")
    return render("systems/minigame_builder.html",
                  template_id=int(template_id) if template_id and template_id.isdigit() else None,
                  category_id=int(category_id) if category_id and category_id.isdigit() else None,
                  **ctx)


# ── Missions ─────────────────────────────────────────────────────────────────

@app.route("/missions")
@require_page("missions")
def missions_page():
    guild_id = get_session_guild_id()
    ctx = get_current_user_context()
    return render("systems/missions.html", **ctx)


# ── Ledger (Phase 3 E3 CLOSEOUT — read-only) ────────────────────────────────

@app.route("/ledger")
@require_page("ledger")
def ledger_page():
    guild_id = get_session_guild_id()

    async def get_recent():
        from utils.ledger import get_guild_ledger
        return await get_guild_ledger(guild_id, limit=100)

    entries = run_async(get_recent())

    async def resolve():
        from utils.discord_user_cache import resolve_users
        ids = [e["user_id"] for e in entries]
        if not ids:
            return {}
        return await resolve_users(guild_id, ids)

    user_map = run_async(resolve())
    ctx      = get_current_user_context()
    return render("systems/ledger.html", entries=entries,
                  user_map=user_map, **ctx)


# ── Inventory (Phase 3 E4 CLOSEOUT — read-only) ─────────────────────────────

@app.route("/inventory")
@require_page("inventory_view")
def inventory_page():
    guild_id = get_session_guild_id()

    async def get_summary():
        from utils.inventory import get_guild_inventory_summary
        from utils.pending_rewards import list_pending
        return (await get_guild_inventory_summary(guild_id, limit=200),
                await list_pending(guild_id))

    items, pending_rewards = run_async(get_summary())

    async def resolve():
        from utils.discord_user_cache import resolve_users
        ids = [it["user_id"] for it in items]
        if not ids:
            return {}
        return await resolve_users(guild_id, ids)

    user_map = run_async(resolve())
    ctx      = get_current_user_context()
    return render("systems/inventory.html",
                  items=items, target_user_id=None, user_map=user_map,
                  pending_rewards=pending_rewards, **ctx)


@app.route("/inventory/<int:user_id>")
@require_page("inventory_view")
def inventory_user_page(user_id: int):
    guild_id = get_session_guild_id()

    async def get_user_items():
        # The same reader the member's own /inventory panel uses, so staff see
        # what the member sees: permanent stacks AND live timed holdings, with
        # the persisted equip slots marked. Read-only — equipping needs the
        # bot's Discord session and stays in the bot.
        from utils.inventory import get_inventory_entries
        from utils.equip_engine import get_equipped
        from utils.timed_ownership import is_role_equippable_entry
        from utils.title_engine import get_equipped_title, TITLE_ITEM_TYPE
        from utils.potion_engine import get_active_effects
        entries = await get_inventory_entries(guild_id, user_id)
        role_slot = await get_equipped(guild_id, user_id)
        title_slot = await get_equipped_title(guild_id, user_id)
        for it in entries:
            if is_role_equippable_entry(it) and role_slot:
                if role_slot.get("entry_key"):
                    it["equipped"] = it["entry_key"] == role_slot["entry_key"]
                else:
                    it["equipped"] = (not it.get("timed")
                                      and it["item_name"] == role_slot["item_name"])
            elif it.get("item_type") == TITLE_ITEM_TYPE and title_slot:
                it["equipped"] = it["item_name"] == title_slot["item_name"]
            else:
                it["equipped"] = False
        from utils.pending_rewards import list_pending
        return (entries, await get_active_effects(guild_id, user_id),
                await list_pending(guild_id, user_id))

    items, active_effects, pending_rewards = run_async(get_user_items())

    async def resolve():
        from utils.discord_user_cache import resolve_users
        return await resolve_users(guild_id, [user_id])

    user_map = run_async(resolve())
    ctx      = get_current_user_context()
    return render("systems/inventory.html",
                  items=items, target_user_id=user_id, user_map=user_map,
                  active_effects=active_effects,
                  pending_rewards=pending_rewards, **ctx)


# ── Trade (read-only history) ───────────────────────────────────────────────

@app.route("/trade")
@require_page("trade")
def trade_page():
    guild_id = get_session_guild_id()
    ctx = get_current_user_context()
    return render("systems/trade.html", **ctx)


# ── Backups (bot-wide — every guild's data lives in one DB file) ───────────

@app.route("/backups")
@require_page("backups")
@require_bot_owner
def backups():
    async def get_backups():
        async with aiosqlite.connect(DB_PATH) as db:
            # id DESC tie-break: created_at is 1-second resolution, and two
            # backups CAN land in the same second (the manual trigger makes
            # this realistic in a way the old daily-only cron never was).
            # Without the tie-break, SQLite's order among tied rows is scan
            # order, not insertion order, so "most recent first" would
            # silently be wrong sometimes.
            cursor = await db.execute("""
                SELECT id, filename, size_bytes, created_at
                FROM backup_log
                ORDER BY created_at DESC, id DESC
            """)
            rows = await cursor.fetchall()
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, r)) for r in rows]

    from cogs.backup import BACKUP_DIR, KEEP_BACKUPS

    def fmt_size(n):
        n = n or 0
        if n >= 1024 * 1024:
            return f"{n / 1024 / 1024:.2f} MB"
        if n >= 1024:
            return f"{n / 1024:.1f} KB"
        return f"{n} B"

    raw_rows = run_async(get_backups())
    rows = []
    for r in raw_rows:
        rows.append({
            **r,
            "size_display":     fmt_size(r["size_bytes"]),
            "created_display":  format_timestamp(r["created_at"]),
            "created_relative": format_relative(r["created_at"]),
            "exists_on_disk":   os.path.exists(os.path.join(BACKUP_DIR, r["filename"])),
        })

    total_display = fmt_size(sum((r["size_bytes"] or 0) for r in raw_rows))

    ctx = get_current_user_context()
    return render(
        "general/backups.html",
        backups=rows,
        total_display=total_display,
        keep_backups=KEEP_BACKUPS,
        backup_dir=BACKUP_DIR,
        **ctx)


# ── Server Tags — Tag-Loyalty Missions + Cross-Server Join Reward ──────────

@app.route("/tag-missions")
@require_page("tagmissions")
def tagmissions_page():
    ctx = get_current_user_context()
    return render("systems/tagmissions.html", **ctx)


@app.route("/tag-partners")
@require_page("tagpartners")
def tagpartners_page():
    ctx = get_current_user_context()
    return render("systems/tagpartners.html", **ctx)


# ── Creator Hub (YouTube / Twitch) ──────────────────────────────────────────
#
# Replaces the old read-only "Announcements" page. Full add/delete/toggle
# CRUD lives client-side via /api/creator/* (dashboard/api/creator.py);
# this route just renders the shell, same pattern as /missions and
# /minigames (both of which also load their data via fetch()).

@app.route("/creator")
@require_page("creator")
def creator_page():
    ctx = get_current_user_context()
    return render("config/creator.html", **ctx)


# ── Config: General ────────────────────────────────────────────────────────────

@app.route("/config/general", methods=["GET", "POST"])
@require_page("general_settings")
def config_general():
    guild_id = get_session_guild_id()

    async def get_settings():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT * FROM guild_settings WHERE guild_id=?", (guild_id,))
            row = await cursor.fetchone()
            if row:
                return dict(zip([d[0] for d in cursor.description], row))
        return {}

    async def save_settings(data: dict):
        # Normalize legacy timezone values to canonical Africa/Cairo on save
        try:
            from utils.timezone import normalize_timezone
            data["timezone"] = normalize_timezone(data.get("timezone", "Africa/Cairo"))
        except Exception:
            pass
        async with aiosqlite.connect(DB_PATH) as db:
            # Currency name/emoji are deliberately absent: Economy owns the
            # currency DISPLAY configuration (utils/currency.py ->
            # /api/economy/currency). Writing them from General Settings
            # would let a prefix/timezone save clobber the owner's currency
            # setup. The old statement named `currency_emoji_id`, a column
            # dropped by the Wallet-pass migration, which made this whole
            # form raise OperationalError on any fresh database.
            await db.execute("""
                INSERT INTO guild_settings
                    (guild_id, prefix, timezone, language,
                     log_channel_id, status_rotation_enabled,
                     status_rotation_interval)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    prefix                   = excluded.prefix,
                    timezone                 = excluded.timezone,
                    language                 = excluded.language,
                    log_channel_id           = excluded.log_channel_id,
                    status_rotation_enabled  = excluded.status_rotation_enabled,
                    status_rotation_interval = excluded.status_rotation_interval,
                    updated_at               = CURRENT_TIMESTAMP
            """, (
                guild_id,
                data.get("prefix", "/"),
                data.get("timezone", "Africa/Cairo"),
                data.get("language", "en"),
                data.get("log_channel_id") or None,
                int(bool(data.get("status_rotation_enabled"))),
                int(data.get("status_rotation_interval", 5)),
            ))
            await db.commit()

    if request.method == "POST":
        _require_form_csrf()
        raw_gid = request.form.get("guild_id")
        ctx     = get_current_user_context()
        if not raw_gid:
            return render("config/general.html", settings=request.form.to_dict(), error="Missing guild context in form submission.", **ctx), 400
        try:
            form_gid = int(raw_gid)
        except (TypeError, ValueError):
            return render("config/general.html", settings=request.form.to_dict(), error="Malformed guild context in form submission.", **ctx), 400

        if form_gid != guild_id:
            return render("config/general.html",
                          settings=request.form.to_dict(),
                          conflict_guild_id=form_gid,
                          active_guild_id=guild_id,
                          error="Server context mismatch: Form was submitted for a different server than the active session.",
                          **ctx), 409

        run_async(save_settings(request.form.to_dict()))
        log_action(guild_id, "Updated general settings", "config_general")
        return redirect(url_for("config_general") + "?saved=1")

    settings = run_async(get_settings())
    ctx      = get_current_user_context()
    return render("config/general.html",
                  settings=settings, saved=request.args.get("saved"), **ctx)


# ── Config: Welcome ────────────────────────────────────────────────────────────

@app.route("/config/welcome", methods=["GET", "POST"])
@require_page("welcome")
def config_welcome():
    guild_id = get_session_guild_id()

    async def get_config():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT * FROM welcome_config WHERE guild_id=?", (guild_id,))
            row = await cursor.fetchone()
            if row:
                return dict(zip([d[0] for d in cursor.description], row))
        return {}

    async def save_config(data: dict):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO welcome_config
                    (guild_id, join_enabled, join_channel_id, auto_role_id,
                     join_message_mode, leave_enabled, leave_channel_id,
                     rules_enabled, rules_channel_id, rules_role_id,
                     rules_button_text)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    join_enabled      = excluded.join_enabled,
                    join_channel_id   = excluded.join_channel_id,
                    auto_role_id      = excluded.auto_role_id,
                    join_message_mode = excluded.join_message_mode,
                    leave_enabled     = excluded.leave_enabled,
                    leave_channel_id  = excluded.leave_channel_id,
                    rules_enabled     = excluded.rules_enabled,
                    rules_channel_id  = excluded.rules_channel_id,
                    rules_role_id     = excluded.rules_role_id,
                    rules_button_text = excluded.rules_button_text,
                    updated_at        = CURRENT_TIMESTAMP
            """, (
                guild_id,
                int(bool(data.get("join_enabled"))),
                data.get("join_channel_id") or None,
                data.get("auto_role_id") or None,
                data.get("join_message_mode", "random"),
                int(bool(data.get("leave_enabled"))),
                data.get("leave_channel_id") or None,
                int(bool(data.get("rules_enabled"))),
                data.get("rules_channel_id") or None,
                data.get("rules_role_id") or None,
                data.get("rules_button_text", "✅ I Accept"),
            ))
            await db.commit()

    if request.method == "POST":
        _require_form_csrf()
        raw_gid = request.form.get("guild_id")
        ctx     = get_current_user_context()
        if not raw_gid:
            return render("config/welcome.html", config=request.form.to_dict(), error="Missing guild context in form submission.", **ctx), 400
        try:
            form_gid = int(raw_gid)
        except (TypeError, ValueError):
            return render("config/welcome.html", config=request.form.to_dict(), error="Malformed guild context in form submission.", **ctx), 400

        if form_gid != guild_id:
            return render("config/welcome.html",
                          config=request.form.to_dict(),
                          conflict_guild_id=form_gid,
                          active_guild_id=guild_id,
                          error="Server context mismatch: Form was submitted for a different server than the active session.",
                          **ctx), 409

        # Server-side delta role assignability validation (WS2)
        from dashboard.utils.role_validation import validate_assignable_role
        curr_cfg = run_async(get_config())
        new_auto = request.form.get("auto_role_id")
        new_rules = request.form.get("rules_role_id")

        if new_auto and str(new_auto).strip() != str(curr_cfg.get("auto_role_id") or "").strip():
            valid, err = validate_assignable_role(guild_id, new_auto, curr_cfg.get("auto_role_id"))
            if not valid:
                return render("config/welcome.html", config=request.form.to_dict(), error=f"Invalid Auto-Role: {err}", **ctx), 400

        if new_rules and str(new_rules).strip() != str(curr_cfg.get("rules_role_id") or "").strip():
            valid, err = validate_assignable_role(guild_id, new_rules, curr_cfg.get("rules_role_id"))
            if not valid:
                return render("config/welcome.html", config=request.form.to_dict(), error=f"Invalid Rules Gate Role: {err}", **ctx), 400

        run_async(save_config(request.form.to_dict()))
        log_action(guild_id, "Updated welcome settings", "config_welcome")
        return redirect(url_for("config_welcome") + "?saved=1")

    config = run_async(get_config())
    ctx    = get_current_user_context()
    return render("config/welcome.html",
                  config=config, saved=request.args.get("saved"), **ctx)


# ── Config: Boost ──────────────────────────────────────────────────────────────

@app.route("/config/boost", methods=["GET", "POST"])
@require_page("boost")
def config_boost():
    guild_id = get_session_guild_id()

    async def get_config():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT * FROM boost_config WHERE guild_id=?", (guild_id,))
            row = await cursor.fetchone()
            if row:
                return dict(zip([d[0] for d in cursor.description], row))
        return {}

    async def save_config(data: dict):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO boost_config
                    (guild_id, enabled, boost1_role_id, boost2_role_id,
                     boost2_channel_id, color_roles_enabled,
                     auto_remove_on_unboost)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    enabled                = excluded.enabled,
                    boost1_role_id         = excluded.boost1_role_id,
                    boost2_role_id         = excluded.boost2_role_id,
                    boost2_channel_id      = excluded.boost2_channel_id,
                    color_roles_enabled    = excluded.color_roles_enabled,
                    auto_remove_on_unboost = excluded.auto_remove_on_unboost
            """, (
                guild_id,
                int(bool(data.get("enabled", True))),
                data.get("boost1_role_id") or None,
                data.get("boost2_role_id") or None,
                data.get("boost2_channel_id") or None,
                int(bool(data.get("color_roles_enabled"))),
                int(bool(data.get("auto_remove_on_unboost", True))),
            ))
            await db.commit()

    if request.method == "POST":
        _require_form_csrf()
        raw_gid = request.form.get("guild_id")
        ctx     = get_current_user_context()
        if not raw_gid:
            return render("config/boost.html", config=request.form.to_dict(), error="Missing guild context in form submission.", **ctx), 400
        try:
            form_gid = int(raw_gid)
        except (TypeError, ValueError):
            return render("config/boost.html", config=request.form.to_dict(), error="Malformed guild context in form submission.", **ctx), 400

        if form_gid != guild_id:
            return render("config/boost.html",
                          config=request.form.to_dict(),
                          conflict_guild_id=form_gid,
                          active_guild_id=guild_id,
                          error="Server context mismatch: Form was submitted for a different server than the active session.",
                          **ctx), 409

        # Server-side delta role assignability validation (WS2)
        from dashboard.utils.role_validation import validate_assignable_role
        curr_cfg = run_async(get_config())
        new_b1 = request.form.get("boost1_role_id")
        new_b2 = request.form.get("boost2_role_id")

        if new_b1 and str(new_b1).strip() != str(curr_cfg.get("boost1_role_id") or "").strip():
            valid, err = validate_assignable_role(guild_id, new_b1, curr_cfg.get("boost1_role_id"))
            if not valid:
                return render("config/boost.html", config=request.form.to_dict(), error=f"Invalid 1st Boost Role: {err}", **ctx), 400

        if new_b2 and str(new_b2).strip() != str(curr_cfg.get("boost2_role_id") or "").strip():
            valid, err = validate_assignable_role(guild_id, new_b2, curr_cfg.get("boost2_role_id"))
            if not valid:
                return render("config/boost.html", config=request.form.to_dict(), error=f"Invalid 2nd Boost Role: {err}", **ctx), 400

        run_async(save_config(request.form.to_dict()))
        log_action(guild_id, "Updated boost config", "config_boost")
        return redirect(url_for("config_boost") + "?saved=1")

    from utils.boost_ledger import get_scan_state, inspect_dashboard_boost_health
    import logging
    config = run_async(get_config())
    # Boost health is best-effort diagnostics — a failing scan or Discord REST
    # call must never turn an otherwise-authorized GET into a 500. Welcome and
    # other config pages have no health dependency and stay resilient; boost
    # now matches that. Fail-closed for data, fail-open for diagnostics.
    scan_state_failed = False
    try:
        scan_state = run_async(get_scan_state(guild_id))
    except Exception as exc:
        logging.getLogger(__name__).warning("get_scan_state failed for guild=%s: %s", guild_id, type(exc).__name__)
        print(f"[BOOST] get_scan_state failed for guild={guild_id}: {exc}")
        scan_state = None
        scan_state_failed = True
    try:
        boost_health = inspect_dashboard_boost_health(guild_id, scan_state=scan_state)
        # get_scan_state failure is not opaque — if the diagnostic source is
        # unavailable, surface a visible safe warning even if inspect itself
        # succeeded with an empty result (e.g. no DISCORD_TOKEN).
        if scan_state_failed and not boost_health.get("warnings"):
            boost_health = {**boost_health, "warnings": ["The Booster health check is temporarily unavailable. Your settings are saved. Reload the page later to check again."], "status": "unknown"}
    except Exception as exc:
        logging.getLogger(__name__).warning("inspect_dashboard_boost_health failed for guild=%s: %s", guild_id, type(exc).__name__)
        print(f"[BOOST] inspect_dashboard_boost_health failed for guild={guild_id}: {exc}")
        # Safe, non-sensitive diagnostic message — visible to admin, not internal details
        boost_health = {"warnings": ["The Booster health check is temporarily unavailable. Your settings are saved. Reload the page later to check again."], "status": "unknown"}
    ctx        = get_current_user_context()
    return render("config/boost.html",
                  config=config, boost_health=boost_health,
                  saved=request.args.get("saved"), **ctx)


# ── Config: Bot Profile (per-server nickname + branding icon) ──────────────────
#
# REGRESSION FIX (creator-notify pass): this route was silently dropped
# from app.py somewhere between the Bot Profile feature landing and the
# Creator Hub delta being built — the file that added /creator and the
# announcements->creator redirect was apparently edited from a copy of
# app.py that predated Bot Profile. dashboard/api/botprofile.py (the
# actual route handlers) was never touched or lost, only this page's
# entry point — restored verbatim from before the Creator Hub delta.

@app.route("/config/botprofile")
@require_page("botprofile")
def config_botprofile():
    ctx = get_current_user_context()
    return render("config/botprofile.html", **ctx)


# ── Config: Announcements (legacy — redirects to /creator) ─────────────────
#
# CREATOR pass: this used to render a read-only view of youtube_config +
# twitch_config. It's fully superseded by /creator (full CRUD), so the
# route stays only so any bookmarked/linked /config/announcements URL
# still lands somewhere useful instead of 404ing.

@app.route("/config/announcements")
@require_page("creator")
def config_announcements():
    return redirect(url_for("creator_page"))


# ── Commands dashboard ─────────────────────────────────────────────────────────

# Behavior-library labels only. Group access membership is verified against the
# running bot snapshot AND Discord registry in command_access_routes.
from utils.command_catalog import GROUPS as _COMMAND_GROUP_LABELS
COMMAND_CATEGORIES = {group: list(names) for group, names in _COMMAND_GROUP_LABELS.items()}
COMMAND_CATEGORIES["Prefix commands"] = ["afk"]

COMMAND_METADATA = {
    "backup_now": {"desc": "Trigger an immediate DB backup (owner only)", "params": []},
    "backup_list": {"desc": "List recent DB backups (owner only)", "params": []},
    "boost_setup": {"desc": "Configure boost roles and announcements", "params": ["boost1_role", "boost2_role", "announce_channel"]},
    "boosters": {"desc": "List current server boosters", "params": []},
    "boostcolor_add": {"desc": "Add a self-pickable color role for boosters", "params": ["role", "requires_boost_level"]},
    "boostcolor_remove": {"desc": "Remove a color role from the boost picker", "params": ["role"]},
    "boostcolor_list": {"desc": "List configured boost color role options", "params": []},
    "boostcolor": {"desc": "Pick your boost color role", "params": ["color"]},
    "botprofile_view": {"desc": "View this server's configured bot profile", "params": []},
    "balance": {"desc": "Check your coin and diamond balance", "params": ["member"]},
    "wallet": {"desc": "Open your private wallet — balances, streak, inventory and receipts", "params": []},
    "streak": {"desc": "Claim your daily streak reward", "params": []},
    "daily": {"desc": "Claim your daily streak reward (alias of /streak)", "params": []},
    "give": {"desc": "Give coins to another member", "params": ["member", "amount"]},
    "convert": {"desc": "Convert coins into diamonds", "params": ["coins"]},
    "richest": {"desc": "View the richest members", "params": []},
    "addcoins": {"desc": "Add coins to a member (admin)", "params": ["member", "amount"]},
    "removecoins": {"desc": "Remove coins from a member (admin)", "params": ["member", "amount"]},
    "adddiamonds": {"desc": "Add diamonds to a member (admin)", "params": ["member", "amount"]},
    "removediamonds": {"desc": "Remove diamonds from a member (admin)", "params": ["member", "amount"]},
    "embed_create": {"desc": "Create and send a custom embed", "params": ["channel", "title", "description", "color", "footer", "image", "thumbnail", "author", "save_as"]},
    "embed_field": {"desc": "Add a field to an existing embed", "params": ["message_id", "field_name", "field_value", "inline"]},
    "embed_edit": {"desc": "Edit an existing embed sent by the bot", "params": ["message_id", "title", "description", "color", "footer", "image", "thumbnail"]},
    "embed_send": {"desc": "Send a saved embed template to a channel", "params": ["name", "channel"]},
    "embed_list": {"desc": "List all saved embed templates", "params": []},
    "embed_delete_template": {"desc": "Delete a saved embed template", "params": ["name"]},
    "event_create": {"desc": "Create and launch a button race event", "params": ["title", "reward_type", "reward_value", "max_winners", "description", "channel", "duration_hours"]},
    "event_list": {"desc": "List recent events", "params": []},
    "rank": {"desc": "View your rank card", "params": ["member"]},
    "leaderboard": {"desc": "View the XP leaderboard", "params": []},
    "level": {"desc": "View and claim level rewards", "params": []},
    "setxp": {"desc": "Set XP for a member (admin)", "params": ["member", "xp"]},
    "setlevel": {"desc": "Place a member at the start of a level (admin)", "params": ["member", "level"]},
    "resetxp": {"desc": "Reset a member's XP and level back to 0 (admin)", "params": ["member"]},
    "resetleaderboard": {"desc": "Force an immediate leaderboard reset for this server (admin)", "params": []},
    "level_test_reset": {"desc": "Preview/reset ONE member's /level reward test state (admin, preview unless confirmed)", "params": ["member", "confirm", "include_delivered", "include_prestige"]},
    "prestige": {"desc": "View your Prestige state (permanent tier + effective tier)", "params": []},
    "minigames_setup": {"desc": "Configure the minigames spawn system (channel + weekly range)", "params": ["channel", "min_events", "max_events", "enabled"]},
    "minigames_spawn": {"desc": "Spawn a minigame right now (manual, admin). Omit the template to let the rotation pick.", "params": ["template_id"]},
    "minigames_stats": {"desc": "View this week's minigames progress", "params": []},
    "missions": {"desc": "View your active missions and progress", "params": []},
    "mission_create": {"desc": "Create a mission (admin)", "params": ["name", "type", "target", "reward_type", "reward_value", "period", "description", "duration_hours", "channel"]},
    "mission_list": {"desc": "List configured missions (admin)", "params": []},
    "mission_remove": {"desc": "Remove a mission by ID (admin)", "params": ["mission_id"]},
    "kick": {"desc": "Kick a member from the server", "params": ["member", "reason"]},
    "ban": {"desc": "Ban a member from the server", "params": ["member", "reason", "delete_days", "duration"]},
    "unban": {"desc": "Unban a user by ID", "params": ["user_id", "reason"]},
    "timeout": {"desc": "Timeout a member for a duration", "params": ["member", "minutes", "reason"]},
    "untimeout": {"desc": "Remove a timeout from a member", "params": ["member", "reason"]},
    "warn": {"desc": "Warn a member", "params": ["member", "reason"]},
    "warnings": {"desc": "View warnings for a member", "params": ["member"]},
    "clearwarnings": {"desc": "Clear all warnings for a member", "params": ["member"]},
    "purge": {"desc": "Delete messages in bulk", "params": ["amount", "member"]},
    "lock": {"desc": "Lock a channel to prevent messages", "params": ["reason"]},
    "unlock": {"desc": "Unlock a previously locked channel", "params": ["reason"]},
    "slowmode": {"desc": "Set slowmode in a channel", "params": ["seconds"]},
    "modlogs": {"desc": "View moderation logs for a member", "params": ["member"]},
    "massban": {"desc": "Ban multiple users by ID at once", "params": ["user_ids", "reason"]},
    "lockdown": {"desc": "Lock all channels across the server", "params": ["reason"]},
    "unlockdown": {"desc": "Unlock all channels across the server", "params": []},
    "mvp_scores": {"desc": "View MVP scores for the active cycle", "params": []},
    "mvp_setup": {"desc": "Configure the MVP system", "params": ["mvp_role", "announce_channel", "cycle_hours", "chat_weight", "voice_weight"]},
    "mvp_force": {"desc": "Force a new MVP cycle immediately (admin)", "params": []},
    "reactionrole_create": {"desc": "Create a reaction role message with buttons", "params": ["channel", "title", "description", "exclusive", "max_roles", "require_confirmation"]},
    "reactionrole_add": {"desc": "Add a role button to a reaction role message", "params": ["message_id", "role", "label", "color", "emoji", "booster_only", "required_role", "expiry_days"]},
    "reactionrole_remove": {"desc": "Remove a role button from a reaction role message", "params": ["message_id", "role"]},
    "reactionrole_list": {"desc": "List all reaction role messages in the server", "params": []},
    "report_setup": {"desc": "Configure the user report system", "params": ["report_channel", "staff_role", "enabled"]},
    "report_list": {"desc": "View recent reports (staff only)", "params": ["status"]},
    "schedule_message": {"desc": "Schedule a message to be sent later (Africa/Cairo)", "params": ["channel", "message", "when", "repeat", "repeat_interval"]},
    "schedule_list": {"desc": "List this server's scheduled messages", "params": []},
    "schedule_cancel": {"desc": "Cancel a scheduled message by ID", "params": ["message_id"]},
    "shop": {"desc": "View the server shop items", "params": []},
    "inventory": {"desc": "View your purchased items and inventory", "params": []},
    "sticky_set": {"desc": "Set a sticky message in a channel", "params": ["channel", "content"]},
    "sticky_remove": {"desc": "Remove the sticky message from a channel", "params": ["channel"]},
    "sticky_list": {"desc": "List all sticky messages in the server", "params": []},
    "ticket_setup": {"desc": "Set up the ticket support system", "params": ["channel", "staff_role", "log_channel", "ticket_category", "categories"]},
    "ticket_add": {"desc": "Add a member to the current ticket", "params": ["member"]},
    "ticket_remove": {"desc": "Remove a member from the current ticket", "params": ["member"]},
    "ticket_close": {"desc": "Close the current ticket", "params": []},
    "trade": {"desc": "Start a trade with another member", "params": ["member"]},
    "trade_history": {"desc": "View your recent trade history", "params": ["member"]},
    "trigger_add": {"desc": "Add an auto-response trigger", "params": ["trigger", "response"]},
    "trigger_remove": {"desc": "Remove a trigger by ID", "params": ["trigger_id"]},
    "trigger_list": {"desc": "List all active triggers", "params": []},
    "trigger_toggle": {"desc": "Enable or disable a trigger", "params": ["trigger_id"]},
    "twitch_setup": {"desc": "Set up Twitch stream live alerts", "params": ["twitch_username", "discord_channel", "ping_role", "give_role", "discord_streamer", "custom_message"]},
    "twitch_remove": {"desc": "Remove a Twitch stream alert", "params": ["entry_id"]},
    "twitch_list": {"desc": "List configured Twitch alert configs", "params": []},
    "welcome_setup": {"desc": "Send the welcome / rules gate embed", "params": ["channel"]},
    "welcome_test": {"desc": "Test the welcome message for yourself", "params": []},
    "youtube_setup": {"desc": "Add a YouTube channel to watch for uploads", "params": ["youtube_url", "discord_channel", "ping_role", "custom_message"]},
    "youtube_remove": {"desc": "Remove a YouTube notification", "params": ["entry_id"]},
    "youtube_list": {"desc": "List YouTube notification configs", "params": []},
    # AFK pass (2026-09-23): prefix-only command, so "prefix": True — the
    # Commands page renders its name/usage as "!afk [reason]" and hides the
    # alias controls (aliases don't route through the prefix bridge).
    "afk": {
        "desc": "Go AFK with an optional reason; mention alerts stay on and your AFK card button shows saved mention messages (prefix command: !afk)",
        "params": ["reason"],
        "prefix": True,
    },
}


@app.route("/commands")
@require_page("commands")
def commands_dashboard():
    from dashboard.utils.discord_command_permissions import (
        COMMAND_ACCESS_USER_MESSAGES,
        EFFECTIVE_RESTRICTION_REASON_LABELS,
        INHERITED_RESTRICTION_LABELS,
        POLICY_KIND_LABELS,
        RESTRICTION_REASON_LABELS,
        SYNC_STATUS_LABELS,
        _stored_policy_rejected_by_runtime,
        classify_slash_command,
        compute_effective_restriction,
        restriction_reason_labels,
    )

    guild_id = get_session_guild_id()

    def _has_items(val):
        if not val:
            return False
        try:
            arr = json.loads(val) if isinstance(val, str) else val
            return bool(arr)
        except Exception:
            return False

    async def get_toggles():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT command_name, enabled, allowed_roles, allowed_channels,
                       cooldown_seconds, aliases, enabled_roles, disabled_roles,
                       enabled_channels, disabled_channels, delete_user_msg,
                       delete_bot_reply, delete_bot_after, custom_cooldown,
                       success_message, error_message, ephemeral, dm_response,
                       bypass_cooldown_roles, require_permission, owner_only,
                       cmd_emoji, category_color, hide_from_help
                FROM command_toggles WHERE guild_id=?
            """, (guild_id,))
            rows   = await cursor.fetchall()
            result = {}
            for r in rows:
                result[r[0]] = {
                    "enabled": r[1], "allowed_roles": r[2],
                    "allowed_channels": r[3], "cooldown": r[4],
                    "aliases": r[5], "enabled_roles": r[6],
                    "disabled_roles": r[7], "enabled_channels": r[8],
                    "disabled_channels": r[9], "delete_user_msg": r[10],
                    "delete_bot_reply": r[11], "delete_bot_after": r[12],
                    "custom_cooldown": r[13], "success_message": r[14],
                    "error_message": r[15], "ephemeral": r[16],
                    "dm_response": r[17], "bypass_cooldown_roles": r[18],
                    "require_permission": r[19], "owner_only": r[20],
                    "cmd_emoji": r[21], "category_color": r[22],
                    "hide_from_help": r[23],
                    "has_restrictions": (
                        _has_items(r[6]) or _has_items(r[7]) or
                        _has_items(r[8]) or _has_items(r[9]) or
                        _has_items(r[2]) or _has_items(r[3])
                    ),
                }
            return result

    async def get_access_policy_modes():
        """Map command_name -> saved visibility mode for this guild's policies.

        Consumed by :func:`compute_effective_restriction`, which decides whether
        a saved policy restricts the command. Kept separate from the legacy
        ``command_toggles`` query because the two tables are independent.

        The role payload is selected alongside the mode so the shared helper can
        tell a policy the runtime evaluator accepts from one it rejects (unknown
        mode or malformed/ill-sized roles), which the parser's generic ``valid``
        flag cannot express (it also covers Discord sync metadata).
        """
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            cursor = await db.execute(
                "SELECT command_name, access_mode, role_ids_json FROM command_access_policies WHERE guild_id=?",
                (guild_id,),
            )
            return {
                str(r[0]): (str(r[1]), r[2])
                for r in await cursor.fetchall()
            }

    toggles = run_async(get_toggles())
    access_modes = run_async(get_access_policy_modes())
    ctx     = get_current_user_context()

    # Calculate summary stats for the commands dashboard
    all_cmds = [cmd for cmds in COMMAND_CATEGORIES.values() for cmd in cmds]

    # One authoritative Restricted calculation for every row and the statistic.
    # The server-rendered baseline knows the saved policy, legacy rules and the
    # static classification (locked A/B); Discord's live registration default is
    # merged in by the browser from /api/commands/access using the same helper.
    discord_slash_count = 0
    for cmd in all_cmds:
        meta = classify_slash_command(cmd)
        entry = toggles.get(cmd)
        is_discord = meta.get("category") != "X"
        if is_discord:
            discord_slash_count += 1
        # Split legacy rules the way runtime enforcement treats them: the role
        # allowlist is superseded by a saved policy, while deny/channel rules
        # keep gating execution and must stay visible as restrictions.
        legacy_active = bool(entry and (
            _has_items(entry.get("disabled_roles"))
            or _has_items(entry.get("enabled_channels"))
            or _has_items(entry.get("disabled_channels"))
            or _has_items(entry.get("allowed_channels"))
        ))
        legacy_allowlist = bool(entry and (
            _has_items(entry.get("enabled_roles"))
            or _has_items(entry.get("allowed_roles"))
        ))
        legacy_owner_only = bool(entry and entry.get("owner_only"))
        # The initial server-rendered Restricted count passes
        # default_member_permissions=None, so it does not yet include Discord's
        # live registration default; the browser merges that from
        # /api/commands/access after load. This affects only the initial
        # dashboard count, never runtime command authorization.
        stored_policy = access_modes.get(cmd)
        effective = compute_effective_restriction(
            policy_kind=meta.get("policy_kind"),
            locked_mode=meta.get("locked_mode"),
            stored_mode=(stored_policy[0] if stored_policy else None),
            legacy_restricted=legacy_active,
            legacy_role_allowlist_restricted=legacy_allowlist,
            legacy_owner_only=legacy_owner_only,
            default_member_permissions=None,
            registered_slash_command=is_discord,
            stored_policy_rejected_by_runtime=bool(
                stored_policy
                and _stored_policy_rejected_by_runtime(
                    stored_policy[0], stored_policy[1], guild_id
                )
            ),
        )
        labels = restriction_reason_labels(effective["reasons"])
        if entry is None:
            entry = {"enabled": 1, "has_restrictions": False}
            toggles[cmd] = entry
        entry["has_restrictions"] = effective["restricted"]
        entry["restriction_reasons"] = effective["reasons"]
        entry["restriction_label"] = " · ".join(labels)
        entry["access_policy_mode"] = (
            stored_policy[0] if stored_policy else None
        )
        entry["legacy_restricted"] = legacy_active
        entry["legacy_owner_only"] = legacy_owner_only
        entry["discord_command"] = is_discord

    total_count = len(all_cmds)
    disabled_count = sum(1 for cmd in all_cmds if toggles.get(cmd, {}).get("enabled", 1) == 0)
    enabled_count = total_count - disabled_count
    restricted_count = sum(
        1 for cmd in all_cmds
        if toggles.get(cmd, {}).get("discord_command")
        and toggles.get(cmd, {}).get("has_restrictions")
    )

    stats = {
        "total": total_count,
        "enabled": enabled_count,
        "disabled": disabled_count,
        "restricted": restricted_count,
        "categories": len(COMMAND_CATEGORIES),
        "discord_slash": discord_slash_count,
        "non_discord": total_count - discord_slash_count,
    }

    acting_user_id = current_user_id()
    is_actual_guild_owner = bool(
        acting_user_id is not None and _is_actual_guild_owner(guild_id, acting_user_id)
    )

    return render("manage/commands.html",
                  categories=COMMAND_CATEGORIES,
                  metadata=COMMAND_METADATA,
                  toggles=toggles,
                  stats=stats,
                  access_error_messages=COMMAND_ACCESS_USER_MESSAGES,
                  restriction_reason_labels=RESTRICTION_REASON_LABELS,
                  effective_restriction_reason_labels=EFFECTIVE_RESTRICTION_REASON_LABELS,
                  policy_kind_labels=POLICY_KIND_LABELS,
                  sync_status_labels=SYNC_STATUS_LABELS,
                  inherited_restriction_labels=INHERITED_RESTRICTION_LABELS,
                  is_actual_guild_owner=is_actual_guild_owner,
                  **ctx)


@app.route("/config/commands", methods=["GET", "POST"])
@require_page("commands")
def config_commands():
    return redirect(url_for("commands_dashboard"))


# ── Commands API ───────────────────────────────────────────────────────────────

@app.route("/api/commands/toggle", methods=["POST"])
@require_page("commands")
def api_command_toggle():
    guild_id = get_session_guild_id()
    data     = request.json or {}
    command  = (data.get("command") or "").strip().lstrip("/")
    if not command:
        return jsonify({"success": False, "error": "Command name is required"}), 400
    enabled  = int(bool(data.get("enabled", True)))

    async def toggle():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO command_toggles (guild_id, command_name, enabled, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, command_name)
                DO UPDATE SET enabled=excluded.enabled, updated_at=CURRENT_TIMESTAMP
            """, (guild_id, command, enabled))
            await db.commit()

    run_async(toggle())
    log_action(guild_id,
               f"{'Enabled' if enabled else 'Disabled'} /{command}", "commands")
    return jsonify({"success": True, "command": command, "enabled": bool(enabled)})


@app.route("/api/commands/bulk-toggle", methods=["POST"])
@require_page("commands")
def api_commands_bulk_toggle():
    guild_id = get_session_guild_id()
    data     = request.json or {}
    commands = data.get("commands", [])
    enabled  = int(bool(data.get("enabled", True)))
    category = data.get("category")

    if not commands:
        if category and category in COMMAND_CATEGORIES:
            commands = COMMAND_CATEGORIES[category]
        else:
            commands = [c for cmds in COMMAND_CATEGORIES.values() for c in cmds]

    async def bulk():
        async with aiosqlite.connect(DB_PATH) as db:
            for cmd in commands:
                await db.execute("""
                    INSERT INTO command_toggles (guild_id, command_name, enabled, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(guild_id, command_name)
                    DO UPDATE SET enabled=excluded.enabled,
                                  updated_at=CURRENT_TIMESTAMP
                """, (guild_id, cmd, enabled))
            await db.commit()

    run_async(bulk())
    desc = f"in category '{category}'" if category else "globally"
    log_action(guild_id,
               f"Bulk {'enabled' if enabled else 'disabled'} {len(commands)} commands {desc}",
               "commands")
    return jsonify({"success": True, "count": len(commands), "enabled": bool(enabled)})


@app.route("/api/commands/settings/<command>", methods=["GET"])
@require_page("commands")
def api_command_settings_get(command: str):
    guild_id = get_session_guild_id()
    cmd_clean = command.strip().lstrip("/")

    async def get():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            pol_cur = await db.execute(
                "SELECT 1 FROM command_access_policies WHERE guild_id=? AND command_name=?",
                (guild_id, cmd_clean),
            )
            has_policy = (await pol_cur.fetchone()) is not None

            cur = await db.execute("""
                SELECT command_name, enabled, allowed_roles, allowed_channels,
                       cooldown_seconds, aliases, enabled_roles, disabled_roles,
                       enabled_channels, disabled_channels, delete_user_msg,
                       delete_bot_reply, delete_bot_after, custom_cooldown,
                       success_message, error_message, ephemeral, dm_response,
                       bypass_cooldown_roles, require_permission, owner_only,
                       cmd_emoji, category_color, hide_from_help
                FROM command_toggles WHERE guild_id=? AND command_name=?
            """, (guild_id, cmd_clean))
            row = await cur.fetchone()
            if not row:
                return {
                    "command_name": cmd_clean,
                    "enabled": 1,
                    "access_policy_managed": has_policy,
                    "legacy_access_superseded": False,
                }
            res = dict(zip([d[0] for d in cur.description], row))
            for id_col in (
                "allowed_roles", "allowed_channels",
                "enabled_roles", "disabled_roles",
                "enabled_channels", "disabled_channels",
                "bypass_cooldown_roles",
            ):
                raw_val = res.get(id_col)
                if isinstance(raw_val, str) and raw_val.strip():
                    try:
                        parsed = json.loads(raw_val)
                        if isinstance(parsed, list):
                            res[id_col] = json.dumps([str(x) for x in parsed])
                    except (TypeError, ValueError):
                        pass
            if not res.get("enabled_roles") and res.get("allowed_roles"):
                res["enabled_roles"] = res["allowed_roles"]
            if not res.get("enabled_channels") and res.get("allowed_channels"):
                res["enabled_channels"] = res["allowed_channels"]

            has_legacy_roles = bool(_parse_legacy_role_id_list(res.get("enabled_roles")))
            res["access_policy_managed"] = has_policy
            res["legacy_access_superseded"] = bool(has_policy and has_legacy_roles)
            return res

    return jsonify(run_async(get()))



# ── Alias advice (dashboard side, never a veto) ─────────────────────────
#
# Which system answers a given message is decided at runtime by
# utils/message_router.py — prefix command > alias > custom command > trigger,
# exactly one winner — and that answer is final. So the dashboard does not get
# to refuse a save because a word is used elsewhere: it gets to *explain* what
# will happen instead.
#
# This is a change of behaviour on purpose. The code before it raised
# ValueError (HTTP 400) for five different "conflicts", which both contradicted
# the router and blocked setups that work fine — e.g. alias `k` next to a
# trigger word `k` is not an error, it just means the trigger stops hearing
# messages that *begin* with `k`. Format problems (spaces, punctuation, length)
# stay hard errors, because those words can never work at all.

ALIAS_MAX_LEN = 32
#: commands the prefix parser owns no matter what (main.py registers them;
#: the bot process, not this Flask app, is the authority, so this is a hint
#: list rather than a source of truth)
ALIAS_BUILTINS = {"sync", "reload", "help"}


def _json_word_list(raw):
    """Parse a JSON array column into normalized alias words."""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return normalize_aliases(parsed)


def normalize_aliases(raw):
    """Strip, lowercase, dedupe — and drop the `!`/`/` people paste in."""
    out = []
    for item in raw or []:
        if not isinstance(item, str):
            continue
        word = item.strip().lower().lstrip("!/")
        if word and word not in out:
            out.append(word)
    return out


def alias_format_error(alias: str):
    """Hard rules only — collisions are not checked here on purpose."""
    if not alias:
        return "An alias can't be empty."
    if len(alias) > ALIAS_MAX_LEN:
        return (f"Alias '{alias}' is too long — {ALIAS_MAX_LEN} characters "
                f"maximum.")
    if any(ch.isspace() for ch in alias):
        return f"Alias '{alias}' can't contain spaces — one word per alias."
    if not alias.replace("-", "").replace("_", "").isalnum():
        return (f"Alias '{alias}' is invalid — use only letters, numbers, "
                f"hyphens and underscores.")
    return None


async def alias_warnings(db, guild_id, command_name, aliases):
    """Non-blocking notes about what these alias words will collide with.

    Takes the open aiosqlite connection so a save doesn't need a second one.
    """
    if not aliases:
        return []

    words = list(aliases)
    notes = []

    def note(kind, alias, message):
        notes.append({"kind": kind, "alias": alias, "message": message})

    for alias in words:
        if alias == command_name:
            note("own-name", alias,
                 f"'{alias}' is already the name of /{command_name}, so the "
                 f"alias adds nothing and Nero ignores it. An alias has to be "
                 f"a different word.")
        if alias in ALIAS_BUILTINS:
            note("prefix", alias,
                 f"'!{alias}' is one of Nero's own commands and keeps that "
                 f"form: prefixed input always goes to it. Bare "
                 f"'{alias}' will still run /{command_name}.")
        if alias in COMMAND_METADATA and alias != command_name:
            note("slash-name", alias,
                 f"'{alias}' is also a command name. Typing it without a "
                 f"prefix now runs /{command_name}; the slash menu entry "
                 f"/{alias} is unaffected.")

    cursor = await db.execute("""
        SELECT guild_id, command_name, aliases FROM command_toggles
        WHERE (guild_id = ? OR guild_id = 0)
          AND aliases IS NOT NULL AND aliases != '[]' AND aliases != ''
    """, (guild_id,))
    for row_guild, other_cmd, aliases_json in await cursor.fetchall():
        try:
            same_row = (int(row_guild) == int(guild_id)
                        and other_cmd == command_name)
        except (TypeError, ValueError):
            same_row = False
        if same_row:
            continue
        for alias in _json_word_list(aliases_json):
            if alias not in words:
                continue
            if int(row_guild or 0) == 0:
                note("global", alias,
                     f"'{alias}' is also stored on the global (guild 0) row "
                     f"for /{other_cmd}. Command settings are read per server, "
                     f"so that row has no effect in a real server — set the "
                     f"alias on this server's row, as you are doing now.")
            else:
                note("duplicate", alias,
                     f"'{alias}' is currently the alias of /{other_cmd} here. "
                     f"Saving moves it to /{command_name} and /{other_cmd} "
                     f"stops answering to it — the most recently saved row "
                     f"owns the word.")

    cursor = await db.execute("""
        SELECT trigger FROM custom_commands
        WHERE (guild_id = ? OR guild_id = 0)
    """, (guild_id,))
    for (trigger,) in await cursor.fetchall():
        token = (trigger or "").strip().lower().lstrip("!")
        if token not in words:
            continue
        note("custom", token,
             f"A custom command '!{token}' also exists. Both keep working — "
             f"'{token}' runs /{command_name}, '!{token}' runs the custom "
             f"command — because aliases are typed bare and have no !-form.")

    cursor = await db.execute("""
        SELECT trigger_words, match_type, fuzzy_match, fuzzy_threshold
        FROM triggers
        WHERE (guild_id = ? OR guild_id = 0) AND enabled = 1
    """, (guild_id,))
    rows = await cursor.fetchall()
    for tw_raw, match_type, fuzzy, threshold in rows:
        for word in [w.strip().lower() for w in (tw_raw or "").split(",")]:
            if not word:
                continue
            for alias in words:
                if word == alias:
                    note("trigger", alias,
                         f"A trigger listens for the whole message "
                         f"'{word}'. One message can only run one thing, and "
                         f"aliases win — so a message that *starts* with "
                         f"'{alias}' now runs /{command_name} instead of "
                         f"getting the auto-reply. Rename the trigger if you "
                         f"want that reply back.")
                elif match_type == "contains" and (alias in word or
                                                    word in alias):
                    note("trigger-substring", alias,
                         f"The trigger '{word}' matches anywhere in a message, "
                         f"so it still fires for most sentences — but a message "
                         f"that starts with '{alias}' runs /{command_name} "
                         f"first (aliases take priority).")
                elif match_type == "startswith" and (
                        word.startswith(alias) or alias.startswith(word)):
                    note("trigger-substring", alias,
                         f"The trigger '{word}' matches the start of a message "
                         f"and overlaps '{alias}'; whichever the router claims "
                         f"first wins, and aliases outrank triggers.")
                elif fuzzy:
                    try:
                        from thefuzz import fuzz
                        ratio = fuzz.partial_ratio(alias, word)
                    except Exception:
                        ratio = 0
                    if ratio >= int(threshold or 80) and alias != word:
                        note("trigger-fuzzy", alias,
                             f"The fuzzy trigger '{word}' scores {ratio} "
                             f"against '{alias}' (threshold "
                             f"{int(threshold or 80)}). The alias wins for "
                             f"messages that begin with '{alias}'; the trigger "
                             f"keeps answering elsewhere.")
    return notes


@app.route("/api/commands/alias-registry")
@require_page("commands")
def api_command_alias_registry():
    """The stored alias map for this guild, for the chip input to annotate.

    Read-only, and deliberately narrow: it reports what is in the database and
    what the bot last reported about building its index. Runtime precedence
    stays in the bot (utils/message_router.py) — the labels below are the only
    place this file mentions it, so the two cannot disagree about behaviour.
    """
    guild_id = get_session_guild_id()

    async def read():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT guild_id, command_name, aliases, enabled, updated_at
                FROM command_toggles
                WHERE (guild_id = ? OR guild_id = 0)
                  AND aliases IS NOT NULL AND aliases != '[]' AND aliases != ''
                ORDER BY updated_at DESC, id DESC
            """, (guild_id,))
            entries, shadowed = {}, []
            for row_guild, cmd_name, aliases_json, enabled, updated in \
                    await cursor.fetchall():
                for alias in _json_word_list(aliases_json):
                    if alias in entries:
                        # newest row already owns it, so this is the loser
                        shadowed.append({
                            "alias": alias, "command": cmd_name,
                            "guild_id": int(row_guild or 0),
                            "reason": "shadowed-by-newer-save",
                        })
                        continue
                    entries[alias] = {
                        "command": cmd_name,
                        "guild_id": int(row_guild or 0),
                        "scope": "global" if int(row_guild or 0) == 0
                        else "server",
                        "enabled": 1 if enabled else 0,
                        "updated_at": str(updated or ""),
                    }

            cursor = await db.execute(
                "SELECT trigger FROM custom_commands "
                "WHERE guild_id = ? OR guild_id = 0", (guild_id,))
            custom = sorted({(t or "").strip().lower().lstrip("!")
                             for (t,) in await cursor.fetchall()
                             if (t or "").strip()})

            cursor = await db.execute(
                "SELECT trigger_words FROM triggers "
                "WHERE (guild_id = ? OR guild_id = 0) AND enabled = 1",
                (guild_id,))
            trigger_words = sorted({
                w.strip().lower()
                for (tw,) in await cursor.fetchall() if tw
                for w in str(tw).split(",") if w.strip()
            })

            cursor = await db.execute(
                "SELECT value FROM bot_settings "
                "WHERE key = 'command_aliases_sync_needed'")
            flag = await cursor.fetchone()
            cursor = await db.execute(
                "SELECT value FROM bot_settings "
                "WHERE key = 'command_aliases_last_sync'")
            last = await cursor.fetchone()

        try:
            last_sync = json.loads(last[0]) if last else None
        except (TypeError, ValueError):
            last_sync = {"raw": last[0] if last else None}
        return entries, shadowed, custom, trigger_words, flag, last_sync

    (entries, shadowed, custom, trigger_words, flag,
     last_sync) = run_async(read())

    return jsonify({
        "success": True,
        "guild_id": guild_id,
        "aliases": entries,
        "shadowed": shadowed,
        "custom_commands": custom,
        "trigger_words": trigger_words,
        "prefix_commands": sorted(ALIAS_BUILTINS),
        "slash_commands": sorted(COMMAND_METADATA),
        "pending_resync": bool(flag and flag[0] == "1"),
        "last_sync": last_sync,
    })


class _LegacyRoleAllowlistSupersededError(Exception):
    pass


def _command_owner_only(guild_id: int, command_name: str) -> bool:
    """Read the legacy owner-only toggle authoritatively (never from the POST body)."""
    try:
        import sqlite3

        with sqlite3.connect(DB_PATH) as db:
            row = db.execute(
                "SELECT owner_only FROM command_toggles WHERE guild_id = ? AND command_name = ?",
                (int(guild_id), str(command_name)),
            ).fetchone()
        return bool(row and row[0])
    except Exception:
        return False


def _is_actual_guild_owner(guild_id: int, user_id: int) -> bool:
    """Only Server Owner config authority: the real Discord guild owner, full stop.

    Deliberately independent of ``_get_permission_level``/``is_trusted_super_admin``:
    OWNER_ID and DEV_ID get an execution exception for this tier (see
    ``utils.command_gating.evaluate_toggle_row``), never a configuration one. A
    session authenticated as OWNER_ID or DEV_ID must still fail this check unless
    that same Discord account is independently the guild's real owner. Reads the
    bot-synced ``bot_guilds.owner_id`` cache (the same source the rest of the
    dashboard already trusts for "who owns this guild"); fails closed (False) if
    that cache is missing, unsynced, or the query errors.
    """
    try:
        import sqlite3

        with sqlite3.connect(DB_PATH) as db:
            row = db.execute(
                "SELECT owner_id FROM bot_guilds WHERE guild_id = ?",
                (int(guild_id),),
            ).fetchone()
        return bool(row and row[0] and int(row[0]) == int(user_id))
    except Exception:
        return False


def _parse_legacy_role_id_list(raw_val) -> list[str]:
    if not raw_val:
        return []
    if isinstance(raw_val, (list, tuple, set)):
        items = list(raw_val)
    elif isinstance(raw_val, str):
        txt = raw_val.strip()
        if not txt:
            return []
        try:
            parsed = json.loads(txt)
        except (TypeError, ValueError):
            return []
        if not isinstance(parsed, list):
            return []
        items = parsed
    else:
        return []

    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, bool) or item is None:
            continue
        s = str(item).strip()
        if s.isascii() and s.isdigit() and s not in seen:
            seen.add(s)
            out.append(s)
    return sorted(out, key=int)


@app.route("/api/commands/settings/<command>", methods=["POST"])
@require_page("commands")
def api_command_settings_save(command: str):
    guild_id  = get_session_guild_id()
    data      = request.json or {}
    cmd_clean = command.strip().lstrip("/")
    if not cmd_clean:
        return jsonify({"success": False, "error": "Invalid command name"}), 400

    has_enabled = "enabled" in data
    enabled_val = int(bool(data["enabled"])) if has_enabled else None

    has_role_allowlist_field = ("enabled_roles" in data) or ("allowed_roles" in data)
    raw_req_roles = (
        data.get("enabled_roles")
        if "enabled_roles" in data
        else data.get("allowed_roles")
    )
    req_role_list = _parse_legacy_role_id_list(raw_req_roles) if has_role_allowlist_field else []

    en_roles  = json.dumps(data.get("enabled_roles", [])) if data.get("enabled_roles") else None
    if en_roles is None and data.get("allowed_roles"):
        en_roles = json.dumps(data.get("allowed_roles", []))
    dis_roles = json.dumps(data.get("disabled_roles", [])) if data.get("disabled_roles") else None
    en_chans  = json.dumps(data.get("enabled_channels", [])) if data.get("enabled_channels") else None
    dis_chans = json.dumps(data.get("disabled_channels", [])) if data.get("disabled_channels") else None

    allow_roles = en_roles
    allow_chans = en_chans

    cooldown_raw = data.get("cooldown_seconds")
    cooldown_sec = int(cooldown_raw) if cooldown_raw is not None and str(cooldown_raw).lstrip("-").isdigit() and int(cooldown_raw) >= 0 else None

    # Aliases: the *format* is enforced, because a word containing a space or
    # punctuation can never match; overlap with other systems is reported as a
    # warning further down instead of blocking the save. Note there is
    # deliberately no minimum length — `k` is the single most requested alias.
    aliases_raw = normalize_aliases(data.get("aliases", []))
    for alias in aliases_raw:
        problem = alias_format_error(alias)
        if problem:
            return jsonify({"success": False, "error": problem}), 400

    aliases = json.dumps(aliases_raw) if aliases_raw else None
    save_warnings = []
    policy_state = {"managed": False, "legacy_superseded": False, "access_mode": None}

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("PRAGMA busy_timeout=5000")

            pol_cur = await db.execute(
                "SELECT access_mode FROM command_access_policies WHERE guild_id = ? AND command_name = ?",
                (guild_id, cmd_clean),
            )
            pol_row = await pol_cur.fetchone()
            has_policy = pol_row is not None
            if has_policy:
                policy_state["access_mode"] = str(pol_row[0])

            leg_cur = await db.execute(
                "SELECT enabled_roles, allowed_roles FROM command_toggles WHERE guild_id = ? AND command_name = ?",
                (guild_id, cmd_clean),
            )
            leg_row = await leg_cur.fetchone()
            existing_en_roles = leg_row[0] if leg_row else None
            existing_allow_roles = leg_row[1] if leg_row else None
            existing_role_list = (
                _parse_legacy_role_id_list(existing_en_roles)
                or _parse_legacy_role_id_list(existing_allow_roles)
            )

            policy_state["managed"] = has_policy
            policy_state["legacy_superseded"] = bool(has_policy and existing_role_list)

            if has_policy and has_role_allowlist_field:
                # Reject any attempt to set, alter, or clear legacy role allowlists
                # when an active command_access_policies row supersedes them; allow
                # independent settings saves when no legacy role allowlist exists
                # and none is requested (e.g. enabled_roles=[]).
                if req_role_list or existing_role_list:
                    raise _LegacyRoleAllowlistSupersededError()

            # Preserve legacy role allowlist columns whenever omitted or managed by a new policy.
            preserve_legacy_roles = has_policy or not has_role_allowlist_field
            effective_en_roles = existing_en_roles if preserve_legacy_roles else en_roles
            effective_allow_roles = existing_allow_roles if preserve_legacy_roles else allow_roles

            # Collected while the row is still in its previous state, so
            # "move this word off /other" reads correctly.
            save_warnings.extend(
                await alias_warnings(db, guild_id, cmd_clean, aliases_raw))

            await db.execute("""
                INSERT INTO command_toggles
                    (guild_id, command_name, enabled, allowed_roles,
                     allowed_channels, cooldown_seconds, aliases,
                     enabled_roles, disabled_roles, enabled_channels,
                     disabled_channels, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, command_name) DO UPDATE SET
                    enabled = CASE WHEN ? IS NOT NULL THEN excluded.enabled ELSE command_toggles.enabled END,
                    allowed_roles = excluded.allowed_roles,
                    allowed_channels = excluded.allowed_channels,
                    cooldown_seconds = excluded.cooldown_seconds,
                    aliases = excluded.aliases,
                    enabled_roles = excluded.enabled_roles,
                    disabled_roles = excluded.disabled_roles,
                    enabled_channels = excluded.enabled_channels,
                    disabled_channels = excluded.disabled_channels,
                    updated_at = CURRENT_TIMESTAMP
            """, (
                guild_id, cmd_clean,
                enabled_val if has_enabled else 1,
                effective_allow_roles, allow_chans,
                cooldown_sec, aliases,
                effective_en_roles, dis_roles, en_chans, dis_chans,
                enabled_val,
            ))

            # Signal the bot to re-sync aliases
            await db.execute("""
                INSERT INTO bot_settings (key, value)
                VALUES ('command_aliases_sync_needed', '1')
                ON CONFLICT(key) DO UPDATE SET value = '1'
            """)
            await db.commit()

    try:
        run_async(save())
    except _LegacyRoleAllowlistSupersededError:
        return jsonify({
            "success": False,
            "code": "legacy_role_allowlist_superseded",
            "command": cmd_clean,
            "access_policy_managed": True,
            "error": (
                f"Role access for /{cmd_clean} is managed by its Command Visibility policy. "
                f"Update role access via /api/commands/access/{cmd_clean} instead."
            ),
        }), 409
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400

    log_action(guild_id, f"Updated settings for /{cmd_clean}", "commands")
    return jsonify({
        "success": True,
        "command": cmd_clean,
        "warnings": save_warnings,
        "access_policy_managed": policy_state["managed"],
        "legacy_access_superseded": policy_state["legacy_superseded"],
        "access_policy_mode": policy_state["access_mode"],
        "owner_only": _command_owner_only(guild_id, cmd_clean),
    })


@app.route("/api/commands/owner-only/<command>", methods=["POST"])
@require_page("commands")
def api_command_owner_only_save(command: str):
    """Only Server Owner (command_toggles.owner_only) — a dedicated, narrowly
    scoped endpoint, deliberately separate from /api/commands/settings/<command>
    and the Command Visibility (access_mode) engine:

    - /api/commands/settings/<command> always rewrites cooldown, aliases, and
      all four role/channel pickers together as one combined payload (that is
      its existing, already-tested contract for its existing caller). Calling
      it with a partial body to flip just one flag would silently blank out
      every field the caller omitted — exactly the kind of unrelated-config
      damage this feature must not cause. This route touches owner_only and
      nothing else, by construction (a single-column UPDATE/INSERT), so nothing
      else on the row can be affected by it.
    - Configuration authority here is intentionally narrower than normal
      dashboard permission: only the guild's actual Discord owner may call
      this, never OWNER_ID/DEV_ID/a trusted super admin acting alone, even
      though @require_page("commands") already let them in the door for
      everything else on this page. See _is_actual_guild_owner.
    """
    guild_id = get_session_guild_id()
    cmd_clean = command.strip().lstrip("/")
    if not cmd_clean:
        return jsonify({"success": False, "error": "Invalid command name"}), 400

    data = request.json or {}
    if "owner_only" not in data:
        return jsonify({"success": False, "error": "owner_only is required"}), 400
    owner_only_val = 1 if data["owner_only"] else 0

    acting_user_id = current_user_id()
    if acting_user_id is None or not _is_actual_guild_owner(guild_id, acting_user_id):
        return jsonify({
            "success": False,
            "code": "only_guild_owner_can_change_owner_only",
            "error": "Only this server's actual Discord owner can change the Only Server Owner setting.",
        }), 403

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute("""
                INSERT INTO command_toggles (guild_id, command_name, owner_only, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, command_name) DO UPDATE SET
                    owner_only = excluded.owner_only,
                    updated_at = CURRENT_TIMESTAMP
            """, (guild_id, cmd_clean, owner_only_val))
            await db.commit()

    run_async(save())
    log_action(
        guild_id,
        f"Set /{cmd_clean} to Only Server Owner" if owner_only_val else f"Removed Only Server Owner from /{cmd_clean}",
        "commands",
    )
    return jsonify({"success": True, "command": cmd_clean, "owner_only": bool(owner_only_val)})


@app.route("/api/commands/bulk-restrict", methods=["POST"])
@require_page("commands")
def api_commands_bulk_restrict():
    guild_id = get_session_guild_id()
    data     = request.json or {}
    category = data.get("category")

    if not category or category not in COMMAND_CATEGORIES:
        return jsonify({"success": False, "error": "Invalid category"}), 400

    commands = COMMAND_CATEGORIES[category]

    has_en_roles  = "enabled_roles" in data
    has_dis_roles = "disabled_roles" in data
    has_en_chans  = "enabled_channels" in data
    has_dis_chans = "disabled_channels" in data

    en_roles  = json.dumps(data.get("enabled_roles", [])) if data.get("enabled_roles") else None
    dis_roles = json.dumps(data.get("disabled_roles", [])) if data.get("disabled_roles") else None
    en_chans  = json.dumps(data.get("enabled_channels", [])) if data.get("enabled_channels") else None
    dis_chans = json.dumps(data.get("disabled_channels", [])) if data.get("disabled_channels") else None

    async def bulk_restrict():
        updated_cmds: list[str] = []
        skipped_cmds: list[str] = []
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            pol_cur = await db.execute(
                "SELECT command_name FROM command_access_policies WHERE guild_id = ?",
                (guild_id,),
            )
            managed_set = {str(r[0]) for r in await pol_cur.fetchall()}

            for cmd in commands:
                is_managed = cmd in managed_set
                updates = []
                params = []
                if has_en_roles:
                    if is_managed:
                        skipped_cmds.append(cmd)
                    else:
                        updates.append("enabled_roles = ?, allowed_roles = ?")
                        params.extend([en_roles, en_roles])
                if has_dis_roles:
                    updates.append("disabled_roles = ?")
                    params.append(dis_roles)
                if has_en_chans:
                    updates.append("enabled_channels = ?, allowed_channels = ?")
                    params.extend([en_chans, en_chans])
                if has_dis_chans:
                    updates.append("disabled_channels = ?")
                    params.append(dis_chans)

                if not updates and is_managed and has_en_roles:
                    # Do not insert a dummy command_toggles row or touch legacy data
                    # when the only requested change was superseded by the new policy.
                    continue

                await db.execute("""
                    INSERT INTO command_toggles (guild_id, command_name, enabled, updated_at)
                    VALUES (?, ?, 1, CURRENT_TIMESTAMP)
                    ON CONFLICT(guild_id, command_name) DO NOTHING
                """, (guild_id, cmd))

                if updates:
                    updates.append("updated_at = CURRENT_TIMESTAMP")
                    sql = f"UPDATE command_toggles SET {', '.join(updates)} WHERE guild_id = ? AND command_name = ?"
                    params.extend([guild_id, cmd])
                    await db.execute(sql, tuple(params))
                updated_cmds.append(cmd)

            await db.commit()
        return updated_cmds, skipped_cmds

    updated_cmds, skipped_cmds = run_async(bulk_restrict())

    if has_en_roles and skipped_cmds and not updated_cmds:
        return jsonify({
            "success": False,
            "code": "legacy_role_allowlist_superseded",
            "status": "rejected_all_managed",
            "category": category,
            "count": 0,
            "updated_commands": [],
            "skipped_commands": skipped_cmds,
            "error": (
                "All commands in this category are managed by Command Visibility policies; "
                "legacy role allowlists were not modified."
            ),
        }), 409

    log_action(guild_id,
               f"Updated restrictions for category '{category}' ({len(updated_cmds)} commands; {len(skipped_cmds)} policy-managed skipped)",
               "commands")
    resp_body = {
        "success": True,
        "status": "partial_skipped_managed" if skipped_cmds else "applied",
        "category": category,
        "count": len(updated_cmds),
        "updated_commands": updated_cmds,
        "skipped_commands": skipped_cmds,
    }
    if skipped_cmds:
        resp_body["code"] = "partial_legacy_role_allowlist_skipped"
    return jsonify(resp_body)


# ── API: Discord Native Command Access Engine (Phase 2) ──────────────────────

# Supported runtime boundary: start.sh launches one Discord Gateway bot process
# (main.py) and one threaded Flask/Werkzeug Dashboard process (dashboard/app.py,
# threaded=True) sharing a single-container SQLite volume. Reference-counted
# per-(guild_id, command_name) locks serialize concurrent saves inside the
# Dashboard process without blocking unrelated commands/guilds and without
# holding SQLite transactions across Discord HTTP requests. (Multi-process WSGI
# workers or multi-replica deployments are outside the supported SQLite/Gateway
# architecture and are NOT protected by in-memory threading.Lock.)
_CMD_ACCESS_SAVE_LOCKS_GUARD = threading.Lock()
_CMD_ACCESS_SAVE_LOCKS: dict[tuple[int, str], list] = {}


@contextlib.contextmanager
def _command_access_save_lock(guild_id: int, command_name: str):
    key = (int(guild_id), str(command_name))
    with _CMD_ACCESS_SAVE_LOCKS_GUARD:
        entry = _CMD_ACCESS_SAVE_LOCKS.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _CMD_ACCESS_SAVE_LOCKS[key] = entry
        entry[1] += 1
        lock = entry[0]

    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _CMD_ACCESS_SAVE_LOCKS_GUARD:
            entry[1] -= 1
            if entry[1] <= 0:
                _CMD_ACCESS_SAVE_LOCKS.pop(key, None)


def _next_unique_policy_updated_at(now_iso: str, previous_updated_at: str | None) -> str:
    """Ensure every policy write carries a distinct ``updated_at`` marker even under frozen/sub-us clocks."""
    if not previous_updated_at or str(previous_updated_at) != str(now_iso):
        return str(now_iso)
    txt = str(now_iso).strip()
    if txt.endswith(("Z", "z")):
        txt = txt[:-1] + "+00:00"
    try:
        bumped = datetime.fromisoformat(txt) + timedelta(microseconds=1)
        return bumped.astimezone(timezone.utc).isoformat()
    except ValueError:
        return f"{now_iso}#1"


def _json_discord_cmd_error(err) -> tuple:
    """Format a structured error response for CommandAccessValidationError / DiscordCommandApiError."""
    payload = {
        "success": False,
        "code": err.code,
        "error": err.message,
    }
    if getattr(err, "discord_code", None) is not None:
        payload["discord_code"] = err.discord_code
    if getattr(err, "retry_after", None) is not None:
        payload["retry_after"] = err.retry_after
    if getattr(err, "extra", None):
        payload.update(err.extra)

    resp = jsonify(payload)
    if err.http_status == 429 and getattr(err, "retry_after", None) is not None:
        resp.headers["Retry-After"] = str(max(1, int(math.ceil(float(err.retry_after)))))
    return resp, err.http_status


def _check_step_up_oauth_status_safe() -> tuple[bool, str]:
    """Return ``(available_bool, status_code_str)`` without exposing any token material."""
    try:
        outcome = require_privileged_oauth_token()
    except TokenVaultConfigError:
        return False, "vault_unconfigured"
    return bool(outcome.ok and outcome.access_token), str(outcome.status)


async def _load_guild_access_policies_db(guild_id: int) -> list[tuple]:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        cursor = await db.execute(
            """
            SELECT command_name, discord_command_id, access_mode,
                   role_ids_json, updated_by, updated_at
            FROM command_access_policies
            WHERE guild_id = ?
            """,
            (int(guild_id),),
        )
        return await cursor.fetchall()


async def _load_single_command_access_policy_db(
    guild_id: int,
    command_name: str,
) -> tuple | None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        cursor = await db.execute(
            """
            SELECT guild_id, command_name, discord_command_id, access_mode,
                   role_ids_json, updated_by, updated_at
            FROM command_access_policies
            WHERE guild_id = ? AND command_name = ?
            """,
            (int(guild_id), str(command_name)),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return (
            int(row[0]),
            str(row[1]),
            str(row[2]),
            str(row[3]),
            str(row[4]),
            int(row[5]),
            str(row[6]),
        )


async def _load_guild_legacy_restrictions_db(
    guild_id: int,
) -> dict[str, dict[str, object]]:
    """Map command_name -> legacy restriction state runtime still enforces.

    ``role_allowlist`` is the legacy ``enabled_roles`` / ``allowed_roles``
    allowlist, which :func:`utils.command_gating.evaluate_toggle_row` skips as
    soon as a saved visibility policy exists. ``active_restricted`` covers the
    deny/channel rules (``disabled_roles``, ``disabled_channels`` and the
    channel allowlist) that remain in force regardless of a policy, so the
    effective-restriction calculation never reports a superseded allowlist as a
    live restriction and never hides one that still gates execution.
    ``owner_only`` is returned as well because runtime enforcement keeps it
    applying even when a policy exists.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        cursor = await db.execute(
            """
            SELECT command_name, enabled_roles, allowed_roles,
                   disabled_roles, enabled_channels, disabled_channels,
                   allowed_channels, owner_only
            FROM command_toggles
            WHERE guild_id = ?
            """,
            (int(guild_id),),
        )
        out: dict[str, dict[str, object]] = {}
        for row in await cursor.fetchall():
            role_allowlist = (
                _parse_legacy_role_id_list(row[1])
                or _parse_legacy_role_id_list(row[2])
            )
            active_restricted = bool(
                _parse_legacy_role_id_list(row[3])
                or _parse_legacy_role_id_list(row[4])
                or _parse_legacy_role_id_list(row[5])
                or _parse_legacy_role_id_list(row[6])
            )
            owner_only = bool(row[7])
            if role_allowlist or active_restricted or owner_only:
                out[str(row[0])] = {
                    "role_allowlist": role_allowlist,
                    "active_restricted": active_restricted,
                    "owner_only": owner_only,
                }
        return out


async def _upsert_command_access_policy_db(
    *,
    guild_id: int,
    command_name: str,
    discord_command_id: str,
    access_mode: str,
    role_ids: list[str],
    updated_by: int,
    updated_at: str,
    expected_policy_marker=None,
) -> None:
    role_ids_json = json.dumps([str(rid) for rid in role_ids], separators=(",", ":"))
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute("BEGIN IMMEDIATE")
        if expected_policy_marker is not None:
            cursor = await db.execute("SELECT discord_command_id,access_mode,role_ids_json,updated_by,updated_at FROM command_access_policies WHERE guild_id=? AND command_name=?", (guild_id, command_name))
            row = await cursor.fetchone()
            if (list(row) if row else None) != expected_policy_marker[0]:
                raise RuntimeError("Policy was superseded before commit")
        await db.execute(
            """
            INSERT INTO command_access_policies
                (guild_id, command_name, discord_command_id, access_mode,
                 role_ids_json, updated_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, command_name) DO UPDATE SET
                discord_command_id = excluded.discord_command_id,
                access_mode        = excluded.access_mode,
                role_ids_json      = excluded.role_ids_json,
                updated_by         = excluded.updated_by,
                updated_at         = excluded.updated_at
            """,
            (
                int(guild_id),
                str(command_name),
                str(discord_command_id),
                str(access_mode),
                role_ids_json,
                int(updated_by),
                str(updated_at),
            ),
        )
        await db.commit()


async def _delete_command_access_policy_db(guild_id, command_name, baseline):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute("SELECT guild_id,command_name,discord_command_id,access_mode,role_ids_json,updated_by,updated_at FROM command_access_policies WHERE guild_id=? AND command_name=?", (guild_id, command_name))
        current = await cursor.fetchone()
        if current != baseline:
            raise RuntimeError("Policy changed before restoring defaults")
        await db.execute("DELETE FROM command_access_policies WHERE guild_id=? AND command_name=?", (guild_id,command_name))
        await db.commit()


@app.route("/api/commands/access", methods=["GET"])
@rate_limit(30, 60)
@require_api_permission(LEVEL_OWNER)
def api_commands_access_list():
    from dashboard.utils.discord_command_permissions import (
        require_live_command_management_authority, CommandAccessValidationError, DiscordCommandApiError,
    )
    guild = get_session_guild_id()
    actor = current_user_id()
    if guild and actor:
        try:
            require_live_command_management_authority(guild, actor)
        except (CommandAccessValidationError, DiscordCommandApiError) as exc:
            return _json_discord_cmd_error(exc)
    return _command_access_payload()


def _command_access_payload(*, force_refresh=False):
    from dashboard.utils.discord_command_permissions import (
        CommandAccessValidationError,
        DiscordCommandApiError,
        PERM_TYPE_CHANNEL,
        PERM_TYPE_USER,
        allow_global_registry_forced_refresh,
        analyze_application_level_overrides,
        classify_slash_command,
        compute_effective_restriction,
        compute_policy_sync_status,
        evaluate_effective_command_access,
        fetch_global_slash_commands,
        fetch_guild_command_permissions,
        parse_stored_policy_row,
    )

    guild_id = get_session_guild_id()
    if not guild_id:
        return jsonify({"success": False, "code": "no_guild_selected", "error": "No server selected."}), 400

    refresh = force_refresh or request.args.get("refresh", "").strip().lower() in ("1", "true", "yes")
    if refresh:
        global_refresh = allow_global_registry_forced_refresh()
        global_refresh_throttled = not global_refresh
    else:
        global_refresh = False
        global_refresh_throttled = False

    step_up_available, oauth_status = _check_step_up_oauth_status_safe()

    try:
        registry = fetch_global_slash_commands(refresh=global_refresh)
        app_id = registry["application_id"]
        perms_snapshot = fetch_guild_command_permissions(
            guild_id, application_id=app_id, refresh=refresh
        )
    except (CommandAccessValidationError, DiscordCommandApiError) as err:
        return _json_discord_cmd_error(err)

    raw_rows = run_async(_load_guild_access_policies_db(guild_id))
    legacy_by_cmd = run_async(_load_guild_legacy_restrictions_db(guild_id))
    stored_by_name: dict[str, dict] = {}
    for row in raw_rows:
        parsed = parse_stored_policy_row(guild_id, row)
        stored_by_name[parsed["command_name"]] = parsed

    app_overrides = perms_snapshot["application_overrides"]
    cmd_overrides_map = perms_snapshot["command_overrides"]
    app_analysis = analyze_application_level_overrides(guild_id, app_overrides)

    live_by_id = {cmd["id"]: cmd for cmd in registry["slash_commands"]}
    live_names = set()
    commands_out = []

    for cmd in registry["slash_commands"]:
        cname = cmd["name"]
        cid = cmd["id"]
        live_names.add(cname)

        meta = classify_slash_command(cname, command_type=cmd["type"])
        stored_raw = stored_by_name.get(cname)
        cmd_ovs = cmd_overrides_map.get(cid, [])
        legacy_info = legacy_by_cmd.get(cname, {})
        legacy_role_ids = legacy_info.get("role_allowlist", [])
        legacy_active = bool(legacy_info.get("active_restricted"))
        legacy_owner_only = bool(legacy_info.get("owner_only"))

        sync_status = compute_policy_sync_status(
            guild_id=guild_id,
            live_command_id=cid,
            stored_policy=stored_raw,
            discord_command_overrides=cmd_ovs,
        )

        cmd_effective = evaluate_effective_command_access(
            guild_id,
            default_member_permissions=cmd["default_member_permissions"],
            application_overrides=app_overrides,
            command_overrides=cmd_ovs,
            required_discord_permissions=meta["required_discord_permissions"],
            configurable=meta["configurable"],
        )

        public_stored = None
        if stored_raw is not None:
            public_stored = {
                "access_mode": stored_raw["access_mode"],
                "role_ids": stored_raw["role_ids"],
                "discord_command_id": stored_raw["discord_command_id"],
                "updated_by": stored_raw["updated_by"],
                "updated_at": stored_raw["updated_at"],
                "valid": stored_raw["valid"],
            }

        # Same helper the /commands render uses, now with Discord's live
        # registration default. This is what the browser uses to keep the
        # Restricted chip/filter truthful.
        effective_restriction = compute_effective_restriction(
            policy_kind=meta["policy_kind"],
            locked_mode=meta["locked_mode"],
            stored_mode=(stored_raw["access_mode"] if stored_raw else None),
            legacy_restricted=legacy_active,
            legacy_role_allowlist_restricted=bool(legacy_role_ids),
            legacy_owner_only=legacy_owner_only,
            default_member_permissions=cmd["default_member_permissions"],
            registered_slash_command=meta["category"] != "X",
            stored_policy_rejected_by_runtime=bool(
                stored_raw["runtime_rejected"] if stored_raw else False
            ),
        )

        commands_out.append({
            "command_name": cname,
            "discord_command_id": cid,
            "description": cmd["description"],
            "default_member_permissions": cmd["default_member_permissions"],
            "category": meta["category"],
            "policy_kind": meta["policy_kind"],
            "configurable": meta["configurable"],
            "allowed_modes": meta["allowed_modes"],
            "locked_mode": meta["locked_mode"],
            "required_discord_permissions": meta["required_discord_permissions"],
            "permission_note": meta["permission_note"],
            "caveats": meta["caveats"],
            "stored_policy": public_stored,
            "discord_overrides": cmd_ovs,
            "has_custom_overrides": bool(cmd_ovs),
            "has_user_overrides": any(ov["type"] == PERM_TYPE_USER for ov in cmd_ovs),
            "has_channel_overrides": any(ov["type"] == PERM_TYPE_CHANNEL for ov in cmd_ovs),
            "inherited_restrictions": cmd_effective["inherited_restrictions"],
            "has_inherited_restrictions": cmd_effective["has_inherited_restrictions"],
            "effective_access_unconditional": cmd_effective["effective_access_unconditional"],
            "effective_restriction_reasons": cmd_effective["effective_restriction_reasons"],
            "effective_restriction": effective_restriction,
            "has_legacy_role_allowlist": bool(legacy_role_ids),
            "legacy_enabled_role_ids": legacy_role_ids,
            "legacy_active_restricted": legacy_active,
            "legacy_role_allowlist_restricted": bool(legacy_role_ids),
            "legacy_owner_only": legacy_owner_only,
            "legacy_access_superseded": bool(stored_raw is not None and legacy_role_ids),
            "sync_status": sync_status,
        })

    # Preserve stored policy rows for renamed or temporarily missing commands without deleting them.
    orphaned_policies = []
    for cname, stored_raw in sorted(stored_by_name.items()):
        if cname in live_names:
            continue
        matched_live = live_by_id.get(stored_raw["discord_command_id"])
        orphaned_policies.append({
            "command_name": cname,
            "discord_command_id": stored_raw["discord_command_id"],
            "access_mode": stored_raw["access_mode"],
            "role_ids": stored_raw["role_ids"],
            "updated_by": stored_raw["updated_by"],
            "updated_at": stored_raw["updated_at"],
            "valid": stored_raw["valid"],
            "sync_status": "command_renamed" if matched_live else "command_deleted_or_unavailable",
            "renamed_to": matched_live["name"] if matched_live else None,
        })

    return jsonify({
        "success": True,
        "guild_id": str(guild_id),
        "application_id": str(app_id),
        "step_up_oauth_available": step_up_available,
        "step_up_oauth_status": oauth_status,
        "step_up_oauth_url": url_for("discord_command_permissions_oauth"),
        "global_registry_refresh_throttled": global_refresh_throttled,
        "application_level_overrides": app_overrides,
        "application_level_widening_role_ids": app_analysis["widening_role_ids"],
        "application_level_widening_user_ids": app_analysis["widening_user_ids"],
        "inherited_restrictions": app_analysis["inherited_restrictions"],
        "has_inherited_restrictions": app_analysis["has_inherited_restrictions"],
        "commands": commands_out,
        "orphaned_policies": orphaned_policies,
    })


@app.route("/api/commands/access/<path:command_name>", methods=["POST"])
@rate_limit(20, 60)
@require_api_permission(LEVEL_OWNER)
def api_commands_access_update(command_name: str):
    from dashboard.utils import command_access_service as service
    guild_id = get_session_guild_id()
    if not guild_id:
        return jsonify(success=False, error="No server selected."), 400
    command_name = (command_name or "").strip()
    if command_name.startswith("/"):
        command_name = command_name[1:].strip()
    try:
        with service.writer(DB_PATH, guild_id, command_name):
            response = app.make_response(_apply_command_access(command_name))
            if response.status_code == 200:
                service.forget_inheritance(DB_PATH, guild_id, command_name.lstrip("/"))
            return response
    except service.AccessConflict as exc:
        return jsonify(success=False, code="command_access_conflict", error=str(exc)), 409


def _apply_command_access(command_name: str, supplied_data=None, *, reset_default=False, saved_at_override=None, expected_overrides=None, expected_policy_marker=None):
    """Shared verified single-command primitive; caller holds SQLite writer reservation."""
    from dashboard.utils.discord_command_permissions import (
        CommandAccessValidationError,
        DiscordCommandApiError,
        analyze_application_level_overrides,
        build_discord_permissions_list,
        classify_slash_command,
        compute_effective_restriction,
        detect_replaceable_command_overrides,
        evaluate_discord_user_command_authority,
        evaluate_effective_command_access,
        fetch_global_slash_commands,
        fetch_guild_command_permissions,
        fetch_live_guild_auth_snapshot,
        invalidate_guild_command_permissions_cache,
        normalize_permission_tuples,
        put_and_verify_command_permissions,
        utc_iso_now,
        validate_policy_request,
    )

    guild_id = get_session_guild_id()
    if not guild_id:
        return jsonify({"success": False, "code": "no_guild_selected", "error": "No server selected."}), 400

    # Require explicit X-Guild-ID header on write operations to prevent cross-tab races.
    raw_hdr_gid = request.headers.get("X-Guild-ID")
    if raw_hdr_gid is None or not str(raw_hdr_gid).strip():
        return jsonify({
            "success": False,
            "code": "MISSING_GUILD_CONTEXT",
            "error": "X-Guild-ID header is required for command access updates.",
        }), 400

    acting_uid = current_user_id()
    if not acting_uid:
        return jsonify({"success": False, "code": "unauthenticated", "error": "Not logged in."}), 401

    data = supplied_data if supplied_data is not None else request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "code": "invalid_json", "error": "JSON object body is required."}), 400

    raw_confirm = data.get("confirm_replace", False)
    if not isinstance(raw_confirm, bool):
        return jsonify({
            "success": False,
            "code": "invalid_confirm_replace",
            "error": "confirm_replace must be a boolean.",
        }), 400
    confirm_replace = raw_confirm

    clean_cmd = (command_name or "").strip()
    if clean_cmd.startswith("/"):
        clean_cmd = clean_cmd[1:].strip()
    if not clean_cmd:
        return jsonify({"success": False, "code": "invalid_command", "error": "Invalid command name."}), 400

    # 1. Fail-closed static matrix pre-check (Category A, B, non-slash/retired)
    static_meta = classify_slash_command(clean_cmd)
    if static_meta["category"] == "A":
        return jsonify({
            "success": False,
            "code": "command_excluded",
            "error": f"/{clean_cmd} is permanently restricted to bot owners/developers.",
        }), 403
    if static_meta["category"] == "B":
        return jsonify({
            "success": False,
            "code": "command_admin_locked",
            "error": f"/{clean_cmd} requires Discord Administrator and cannot be delegated.",
        }), 403
    if static_meta["category"] == "X":
        return jsonify({
            "success": False,
            "code": "unsupported_command_type",
            "error": f"'{clean_cmd}' is not an active configurable Slash Command.",
            "reason": static_meta.get("non_slash_reason"),
        }), 400

    # 2. Validate requested mode & role_ids strictly before any Discord write
    try:
        clean_mode, validated_role_ids = validate_policy_request(
            guild_id,
            data.get("mode"),
            data.get("role_ids"),
        )
    except CommandAccessValidationError as err:
        return _json_discord_cmd_error(err)

    # Serialize the complete read -> preflight -> Discord PUT -> SQLite upsert -> compensation
    # sequence per (guild_id, command_name) without blocking other commands or guilds.
    with _command_access_save_lock(guild_id, clean_cmd):
        # 3. Resolve live registered CHAT_INPUT command on Discord
        try:
            registry = fetch_global_slash_commands()
            app_id = registry["application_id"]
            non_slash_names = {c["name"] for c in registry["excluded_non_slash"]}
            if clean_cmd in non_slash_names:
                return jsonify({
                    "success": False,
                    "code": "unsupported_command_type",
                    "error": f"'{clean_cmd}' is not a Slash (CHAT_INPUT) command.",
                }), 400

            live_cmd = next((c for c in registry["slash_commands"] if c["name"] == clean_cmd), None)
            if live_cmd is None:
                # Refresh once in case the command was just synced/re-registered.
                registry = fetch_global_slash_commands(application_id=app_id, refresh=True)
                if clean_cmd in {c["name"] for c in registry["excluded_non_slash"]}:
                    return jsonify({
                        "success": False,
                        "code": "unsupported_command_type",
                        "error": f"'{clean_cmd}' is not a Slash (CHAT_INPUT) command.",
                    }), 400
                live_cmd = next((c for c in registry["slash_commands"] if c["name"] == clean_cmd), None)

            if live_cmd is None:
                return jsonify({
                    "success": False,
                    "code": "command_not_registered",
                    "error": f"/{clean_cmd} is not currently registered on Discord.",
                }), 404

            live_meta = classify_slash_command(live_cmd["name"], command_type=live_cmd["type"])
            if not live_meta["configurable"]:
                return jsonify({
                    "success": False,
                    "code": "command_unclassified",
                    "error": f"/{clean_cmd} is locked (fail-closed) until explicitly classified.",
                }), 403

            from utils.command_catalog import read_runtime_catalog, COMMAND_GROUP
            runtime_catalog = read_runtime_catalog(DB_PATH)
            runtime_command = runtime_catalog.get(clean_cmd) if runtime_catalog else None
            if not runtime_command or not COMMAND_GROUP.get(clean_cmd) or runtime_command.get("group") != COMMAND_GROUP.get(clean_cmd):
                return jsonify(success=False, code="command_access_conflict", error="Runtime catalog is unavailable or command is not verified. Synchronize the bot and refresh."), 409

            # 4. Fresh live Discord preflight: guild membership, user permissions, timeout status,
            #    role existence, user role hierarchy (NOT bot role), non-Admin command usability,
            #    and channel/user override resource authority.
            guild_snapshot = fetch_live_guild_auth_snapshot(guild_id, acting_uid)
            perms_snapshot = fetch_guild_command_permissions(
                guild_id, application_id=app_id, refresh=True
            )
            app_overrides = perms_snapshot["application_overrides"]
            existing_cmd_overrides = list(
                perms_snapshot["command_overrides"].get(live_cmd["id"], [])
            )

            evaluate_discord_user_command_authority(
                guild_snapshot=guild_snapshot,
                acting_user_id=acting_uid,
                selected_role_ids=validated_role_ids,
                existing_command_overrides=existing_cmd_overrides,
                command_obj=live_cmd,
                application_overrides=app_overrides,
            )
        except (CommandAccessValidationError, DiscordCommandApiError) as err:
            return _json_discord_cmd_error(err)

        desired_permissions = build_discord_permissions_list(
            guild_id, clean_mode, validated_role_ids
        )

        if reset_default:
            desired_permissions = []

        # 5. Block access-widening application-level overrides before administrators/roles
        app_analysis = analyze_application_level_overrides(
            guild_id,
            app_overrides,
            command_overrides=desired_permissions,
            default_member_permissions=live_cmd["default_member_permissions"],
            required_discord_permissions=live_meta["required_discord_permissions"],
            configurable=live_meta["configurable"],
            target_mode=clean_mode,
            selected_role_ids=validated_role_ids,
        )
        if not reset_default and app_analysis["has_conflict"]:
            return jsonify({
                "success": False,
                "code": "app_level_conflict",
                "error": (
                    "Server-wide Discord Integration overrides grant broader access that "
                    "cannot be removed by a per-command restriction. Remove the conflicting "
                    "application-level overrides in Discord Server Settings > Integrations first."
                ),
                "conflicting_role_ids": app_analysis["conflicting_role_ids"],
                "conflicting_user_ids": app_analysis["conflicting_user_ids"],
            }), 409

        if expected_overrides is not None and normalize_permission_tuples(existing_cmd_overrides) != normalize_permission_tuples(expected_overrides):
            return jsonify(success=False, code="command_access_conflict", error="Discord overrides changed after preview. Retry with fresh state."), 409

        # 6. Protect existing command-level user/channel overrides unless confirm_replace=true
        replaceable = detect_replaceable_command_overrides(guild_id, existing_cmd_overrides)
        if replaceable["requires_confirmation"] and not confirm_replace:
            return jsonify({
                "success": False,
                "code": "confirm_replace_required",
                "error": (
                    f"/{clean_cmd} currently has custom user or channel overrides in Discord "
                    "that will be replaced by saving this policy. Confirm replacement to proceed."
                ),
                "existing_user_overrides": replaceable["user_overrides"],
                "existing_channel_overrides": replaceable["channel_overrides"],
            }), 409

        # 7. Resolve strictly user-bound step-up OAuth Bearer token (never Bot token, never cookie)
        try:
            token_outcome = require_privileged_oauth_token()
        except TokenVaultConfigError:
            return jsonify({
                "success": False,
                "code": "oauth_vault_unconfigured",
                "error": "Server OAuth token vault is not configured.",
            }), 503

        if not token_outcome.ok or not token_outcome.access_token:
            step_up_url = url_for("discord_command_permissions_oauth")
            if token_outcome.status in ("insufficient_scope", "legacy_session_unprivileged"):
                return jsonify({
                    "success": False,
                    "code": "oauth_step_up_required",
                    "error": "Additional Discord authorization is required to update command permissions.",
                    "step_up_oauth_url": step_up_url,
                }), 403
            if token_outcome.status == "refresh_transient_error":
                return jsonify({
                    "success": False,
                    "code": "oauth_refresh_unavailable",
                    "error": "Unable to refresh your Discord authorization right now. Please try again.",
                }), 502
            return jsonify({
                "success": False,
                "code": "oauth_reauth_required",
                "error": "Your Discord command-permissions authorization expired or was revoked. Please re-authorize.",
                "step_up_oauth_url": step_up_url,
            }), 401

        prior_command_permissions = list(existing_cmd_overrides)

        # Capture pre-PUT SQLite baseline (short-lived read connection closed BEFORE HTTP PUT)
        # so any post-PUT SQLite exception can distinguish committed vs uncommitted vs superseded.
        try:
            baseline_policy_row = run_async(
                _load_single_command_access_policy_db(guild_id, clean_cmd)
            )
        except Exception:
            return jsonify({
                "success": False,
                "code": "database_unavailable",
                "error": "Local policy database is currently unavailable. No Discord changes were made.",
            }), 503

        if expected_policy_marker is not None:
            actual_marker = list(baseline_policy_row[2:]) if baseline_policy_row else None
            if actual_marker != expected_policy_marker[0]:
                return jsonify(success=False, code="command_access_conflict", error="Local policy changed before application."), 409

        # 8. Single-command PUT to Discord + strict identity & tuple verification (no SQLite lock held)
        try:
            if normalize_permission_tuples(existing_cmd_overrides) == normalize_permission_tuples(desired_permissions):
                verified_discord_overrides = list(existing_cmd_overrides)
            else:
                verified_discord_overrides = put_and_verify_command_permissions(
                    application_id=app_id,
                    guild_id=guild_id,
                    command_id=live_cmd["id"],
                    user_access_token=token_outcome.access_token,
                    permissions_payload=desired_permissions,
                )
        except DiscordCommandApiError as err:
            if err.http_status == 401:
                oauth_sid = session.get("oauth_session_id")
                if oauth_sid:
                    delete_oauth_token(oauth_sid, acting_uid)
                return jsonify({
                    "success": False,
                    "code": "oauth_reauth_required",
                    "error": err.message,
                    "step_up_oauth_url": url_for("discord_command_permissions_oauth"),
                }), 401
            return _json_discord_cmd_error(err)

        # 9. Persist confirmed policy in SQLite; verify ambiguous commits before any compensation
        saved_at = saved_at_override or _next_unique_policy_updated_at(
            utc_iso_now(),
            baseline_policy_row[6] if baseline_policy_row is not None else None,
        )
        expected_role_ids_json = json.dumps(
            [str(rid) for rid in validated_role_ids], separators=(",", ":")
        )
        intended_row = (
            int(guild_id),
            str(clean_cmd),
            str(live_cmd["id"]),
            str(clean_mode),
            expected_role_ids_json,
            int(acting_uid),
            str(saved_at),
        )

        if reset_default:
            intended_row = None

        persisted_ok = False
        try:
            if reset_default:
                run_async(_delete_command_access_policy_db(guild_id, clean_cmd, baseline_policy_row))
            else:
                run_async(
                    _upsert_command_access_policy_db(
                        guild_id=guild_id,
                        command_name=clean_cmd,
                        discord_command_id=live_cmd["id"],
                        access_mode=clean_mode,
                        role_ids=validated_role_ids,
                        updated_by=acting_uid,
                        updated_at=saved_at,
                        expected_policy_marker=[list(baseline_policy_row[2:]) if baseline_policy_row else None],
                    )
                )
            persisted_ok = True
        except Exception as db_exc:
            # Re-read SQLite before rolling back so we never clobber an ambiguous commit
            # that actually succeeded or a newer policy that superseded our baseline.
            reread_ok = False
            current_policy_row = None
            try:
                current_policy_row = run_async(
                    _load_single_command_access_policy_db(guild_id, clean_cmd)
                )
                reread_ok = True
            except Exception as reread_exc:
                invalidate_guild_command_permissions_cache(guild_id)
                print(
                    f"[COMMAND_ACCESS][CRITICAL] SQLite upsert raised {type(db_exc).__name__} "
                    f"and state re-read failed ({type(reread_exc).__name__}) for "
                    f"guild_id={guild_id}, command={clean_cmd}; preserving current state."
                )
                return jsonify({
                    "success": False,
                    "code": "persistence_outcome_indeterminate",
                    "compensated": False,
                    "partial_failure": True,
                    "error": (
                        "Discord command permissions were updated, but the local database "
                        "outcome could not be verified safely. Current Discord state was "
                        "preserved rather than risking a stale rollback."
                    ),
                }), 500

            if reread_ok and current_policy_row == intended_row:
                print(
                    f"[COMMAND_ACCESS][WARN] SQLite upsert raised {type(db_exc).__name__} "
                    f"after committing intended policy (guild_id={guild_id}, command={clean_cmd}); "
                    f"confirmed committed via re-read."
                )
                persisted_ok = True
            elif reread_ok and current_policy_row != baseline_policy_row:
                invalidate_guild_command_permissions_cache(guild_id)
                print(
                    f"[COMMAND_ACCESS][WARN] SQLite upsert failed ({type(db_exc).__name__}) "
                    f"and stored policy changed concurrently for guild_id={guild_id}, "
                    f"command={clean_cmd}; skipping stale Discord rollback."
                )
                return jsonify({
                    "success": False,
                    "code": "persistence_superseded_no_rollback",
                    "compensated": False,
                    "partial_failure": True,
                    "error": (
                        "Local policy persistence did not complete and a newer policy state "
                        "was detected; skipped rollback to avoid overwriting newer permissions."
                    ),
                }), 500
            else:
                print(
                    f"[COMMAND_ACCESS][ERROR] SQLite upsert confirmed uncommitted after Discord PUT "
                    f"(guild_id={guild_id}, command={clean_cmd}, command_id={live_cmd['id']}, "
                    f"err={type(db_exc).__name__}); attempting verified Discord rollback."
                )
                compensated = False
                try:
                    latest_overrides = fetch_guild_command_permissions(guild_id, application_id=app_id, refresh=True)["command_overrides"].get(live_cmd["id"], [])
                    if normalize_permission_tuples(latest_overrides) != normalize_permission_tuples(desired_permissions):
                        raise RuntimeError("Discord permissions changed; refusing stale compensation")
                    put_and_verify_command_permissions(
                        application_id=app_id,
                        guild_id=guild_id,
                        command_id=live_cmd["id"],
                        user_access_token=token_outcome.access_token,
                        permissions_payload=prior_command_permissions,
                    )
                    compensated = True
                except Exception as comp_exc:
                    invalidate_guild_command_permissions_cache(guild_id)
                    print(
                        f"[COMMAND_ACCESS][CRITICAL] Discord rollback compensation FAILED "
                        f"(guild_id={guild_id}, command={clean_cmd}, command_id={live_cmd['id']}, "
                        f"err={type(comp_exc).__name__})."
                    )
                    return jsonify({
                        "success": False,
                        "code": "persistence_failed_uncompensated",
                        "compensated": False,
                        "partial_failure": True,
                        "error": (
                            "Discord command permissions were updated, local policy persistence "
                            "failed, and automatic rollback to prior Discord permissions could "
                            "not be verified."
                        ),
                    }), 500

                return jsonify({
                    "success": False,
                    "code": "persistence_failed_compensated",
                    "compensated": compensated,
                    "partial_failure": False,
                    "error": (
                        "Local database write failed; Discord command permissions were "
                        "rolled back to their previous state."
                    ),
                }), 500

        assert persisted_ok
        post_effective = evaluate_effective_command_access(
            guild_id,
            default_member_permissions=live_cmd["default_member_permissions"],
            application_overrides=app_overrides,
            command_overrides=verified_discord_overrides,
            required_discord_permissions=live_meta["required_discord_permissions"],
            configurable=live_meta["configurable"],
        )
        legacy_map = run_async(_load_guild_legacy_restrictions_db(guild_id))
        legacy_info = legacy_map.get(clean_cmd, {})
        legacy_role_ids = legacy_info.get("role_allowlist", [])
        legacy_active = bool(legacy_info.get("active_restricted"))
        legacy_owner_only = bool(legacy_info.get("owner_only"))

    log_action(
        guild_id,
        f"Updated Discord access policy for /{clean_cmd} -> {clean_mode}",
        "commands",
        details=f"command_id={live_cmd['id']} roles={len(validated_role_ids)}",
    )

    return jsonify({
        "success": True,
        "guild_id": str(guild_id),
        "command_name": clean_cmd,
        "discord_command_id": live_cmd["id"],
        "policy": {
            "access_mode": clean_mode,
            "role_ids": validated_role_ids,
            "discord_command_id": live_cmd["id"],
            "updated_by": str(acting_uid),
            "updated_at": saved_at,
        },
        "discord_overrides": verified_discord_overrides,
        "inherited_restrictions": post_effective["inherited_restrictions"],
        "has_inherited_restrictions": post_effective["has_inherited_restrictions"],
        "effective_access_unconditional": post_effective["effective_access_unconditional"],
        "effective_restriction_reasons": post_effective["effective_restriction_reasons"],
        "has_legacy_role_allowlist": bool(legacy_role_ids),
        "legacy_enabled_role_ids": legacy_role_ids,
        "legacy_active_restricted": legacy_active,
        "legacy_role_allowlist_restricted": bool(legacy_role_ids),
        "legacy_owner_only": legacy_owner_only,
        "legacy_access_superseded": bool(legacy_role_ids),
        "caveats": live_meta["caveats"],
        "required_discord_permissions": live_meta["required_discord_permissions"],
        "effective_restriction": compute_effective_restriction(
            policy_kind=live_meta["policy_kind"],
            locked_mode=live_meta["locked_mode"],
            stored_mode=clean_mode,
            legacy_restricted=legacy_active,
            legacy_role_allowlist_restricted=bool(legacy_role_ids),
            legacy_owner_only=legacy_owner_only,
            default_member_permissions=live_cmd["default_member_permissions"],
            registered_slash_command=live_meta["category"] != "X",
        ),
    })


from dashboard.utils.command_access_routes import register as _register_command_groups
_register_command_groups(app, globals())


# ── Config: Access ─────────────────────────────────────────────────────────────

@app.route("/config/access", methods=["GET", "POST"])
@require_page("dashboard_access")
def config_access():
    guild_id = get_session_guild_id()

    async def get_users():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, user_id, permission_level,
                       added_by_name, enabled, added_at
                FROM dashboard_users WHERE guild_id=?
                ORDER BY added_at DESC
            """, (guild_id,))
            return await cursor.fetchall()

    async def add_user(user_id: int, level: str):
        user = current_user()
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO dashboard_users
                    (guild_id, user_id, permission_level,
                     added_by, added_by_name)
                VALUES (?,?,?,?,?)
                ON CONFLICT DO NOTHING
            """, (
                guild_id, user_id, level,
                current_user_id(),
                user.get("username") if user else "Unknown",
            ))
            await db.commit()

    async def remove_user(entry_id: int):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM dashboard_users WHERE id=? AND guild_id=?",
                (entry_id, guild_id))
            await db.commit()

    if request.method == "POST":
        submitted_token = request.form.get("csrf_token", "")
        if not submitted_token or submitted_token != session.get("csrf_token"):
            abort(403)

        raw_gid = request.form.get("guild_id")
        ctx     = get_current_user_context()
        users   = run_async(get_users())

        async def resolve():
            from utils.discord_user_cache import resolve_users
            ids = [u[1] for u in users]
            if not ids:
                return {}
            return await resolve_users(guild_id, ids)

        user_map = run_async(resolve())

        if not raw_gid:
            return render("config/access.html", users=users, user_map=user_map, error="Missing guild context in form submission.", **ctx), 400
        try:
            form_gid = int(raw_gid)
        except (TypeError, ValueError):
            return render("config/access.html", users=users, user_map=user_map, error="Malformed guild context in form submission.", **ctx), 400

        if form_gid != guild_id:
            return render("config/access.html",
                          users=users,
                          user_map=user_map,
                          conflict_guild_id=form_gid,
                          active_guild_id=guild_id,
                          error="Server context mismatch: Form was submitted for a different server than the active session.",
                          **ctx), 409

        action = request.form.get("action")
        if action == "add":
            raw_uid = (request.form.get("user_id") or "").strip()
            if not raw_uid.isascii() or not raw_uid.isdigit():
                return render("config/access.html", users=users, user_map=user_map, error="Invalid Discord user ID.", **ctx), 400
            uid = int(raw_uid)
            if not 0 < uid <= 2**63 - 1:
                return render("config/access.html", users=users, user_map=user_map, error="Discord user ID out of range.", **ctx), 400
            level = (request.form.get("level") or "moderator").strip().lower()
            if level not in {"moderator", "admin", "owner"}:
                return render("config/access.html", users=users, user_map=user_map, error="Invalid permission level.", **ctx), 400
            run_async(add_user(uid, level))
            log_action(guild_id, f"Added {uid} as {level}",
                       "config_access", target_id=uid)
        elif action == "remove":
            raw_entry = (request.form.get("entry_id") or "").strip()
            if not raw_entry.isascii() or not raw_entry.isdigit() or int(raw_entry) <= 0:
                return render("config/access.html", users=users, user_map=user_map, error="Invalid access entry ID.", **ctx), 400
            entry_id = int(raw_entry)
            run_async(remove_user(entry_id))
            log_action(guild_id, f"Removed entry {entry_id}", "config_access")
        return redirect(url_for("config_access"))

    users = run_async(get_users())

    async def resolve():
        from utils.discord_user_cache import resolve_users
        ids = [u[1] for u in users]
        if not ids:
            return {}
        return await resolve_users(guild_id, ids)

    user_map = run_async(resolve())
    ctx      = get_current_user_context()
    return render("config/access.html", users=users, user_map=user_map, **ctx)


# ── Member edit API ────────────────────────────────────────────────────────────

@app.route("/api/edit-member", methods=["POST"])
@require_page("members_edit")
def api_edit_member():
    guild_id  = get_session_guild_id()
    data      = request.json
    user_id   = data.get("user_id")
    xp        = max(0, int(data.get("xp", 0)))
    # This route overwrites the wallet ABSOLUTELY with the values the form
    # holds, so two rules protect a balance the form does not know about:
    #
    #   * A currency whose field is ABSENT is left alone. (The Members-page
    #     modal predates diamonds and sends none; an absent field used to
    #     default to 0 and silently destroyed the member's diamonds.)
    #   * A currency whose field is PRESENT is being written, and then the
    #     matching snapshot - `expected_coins` / `expected_diamonds`, the value
    #     the form was opened with - is REQUIRED. It is compared under the
    #     write lock below; a missing, unreadable or stale snapshot is refused
    #     and nothing is written. Without it a form opened before the member
    #     spent or earned would hand a Shop charge back or wipe earnings.
    #     There is no fallback to the old unconditional overwrite.
    def _amount(key):
        raw = data.get(key)
        if raw is None:
            return None
        if isinstance(raw, bool):
            raise ValueError(key)
        return int(raw)

    wallet_request = {}
    for field, snapshot in (("coins", "expected_coins"),
                            ("diamonds", "expected_diamonds")):
        try:
            value = _amount(field)
        except (TypeError, ValueError):
            return jsonify({"success": False,
                            "error": f"Invalid {field} value."}), 400
        if value is None:
            wallet_request[field] = (None, None)
            continue
        try:
            expected = _amount(snapshot)
            unreadable = False
        except (TypeError, ValueError):
            expected, unreadable = None, True
        if expected is None:
            return jsonify({
                "success": False, "code": "WALLET_SNAPSHOT_REQUIRED",
                "error": (f"Changing {field} needs `{snapshot}` - the "
                          f"{field} this form was opened with"
                          + (", as a whole number" if unreadable else "")
                          + ". Nothing was changed; reload the page and try "
                            "again."),
            }), 400
        wallet_request[field] = (max(0, value), expected)
    coins, expected_coins = wallet_request["coins"]
    diamonds, expected_diamonds = wallet_request["diamonds"]
    new_level = calculate_level_from_xp(xp)
    from utils import level_ops as ops
    from utils.level_claims import (
        SOURCE_DASHBOARD, record_crossing, snapshot_multipliers,
    )
    multipliers = run_async(snapshot_multipliers(guild_id, int(user_id)))
    # The dashboard is a second, independent XP mutation path (the bot and the
    # dashboard share one SQLite file), so it gets the same durable operation
    # record as /setxp and /setlevel. Without it an XP change made here would
    # create reward entitlements that no operation id accounts for, and
    # /xp_rollback would have nothing exact to cancel - it would be left guessing
    # from level numbers, which is how rewards earned independently get taken
    # away. The authenticated session user is the actor, so the row names a real
    # person rather than "the dashboard".
    actor_id = int(session.get("user", {}).get("id", 0) or 0) or None
    operation_id = ops.new_operation_id(SOURCE_DASHBOARD)

    async def update():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                # B1: this route is the second XP writer in the whole system (its
                # own process, own event loop) and it used to write `levels`
                # without ever looking at the correction lease. A correction
                # sweeping the same member could therefore reverse a reward and
                # then find the member back at that level - or, worse, delete the
                # claim after this route legitimately re-earned it (audit probe
                # Q). The barrier is written FIRST, inside this transaction, so
                # the decision cannot go stale: either the correction's fence
                # commits first and this call refuses with a retryable 409, or
                # this deferral commits first and the correction re-runs.
                from utils import level_ops as ops
                deferred = await ops.xp_write_barrier(guild_id, int(user_id), db)
                if deferred:
                    await db.commit()      # keep the deferral on the record
                    return {"success": False, "deferred": True,
                            "error": (f"{deferred}. Nothing was changed - "
                                      f"retry this edit when the correction "
                                      f"finishes.")}
                cursor = await db.execute(
                    "SELECT xp FROM levels WHERE guild_id=? AND user_id=?",
                    (guild_id, user_id))
                row = await cursor.fetchone()
                old_xp = row[0] if row else 0
                # A DECREASE is refused here, before anything is written. This
                # page has no correction sweep: it cannot take back a reward the
                # higher level already delivered, nor take the member's
                # correction lease, so accepting the edit would leave delivered
                # rewards in place while the level says they were not earned.
                # `/setlevel` and `/setxp` run the same lease + reconciliation
                # (`utils.level_claims.reconcile_level_drop`) that this route
                # would have to duplicate. Refusing is the whole fix: a decrease
                # that silently skips reconciliation is worse than a redirect.
                if xp < old_xp:
                    await db.execute("ROLLBACK")
                    return {
                        "success": False,
                        "error": (
                            "This form cannot lower a member's XP or level. "
                            "Lowering XP can leave rewards that the higher "
                            "level already unlocked, and this page does not run "
                            "the reward correction. Use /setlevel or /setxp in "
                            "Discord instead - both reconcile unclaimed and "
                            "already-delivered rewards and take the member's "
                            "correction lease. Nothing was changed."),
                    }
                if xp > old_xp:
                    from utils.xp_calculator import is_member_blacklisted
                    if await is_member_blacklisted(guild_id, int(user_id), db=db):
                        await db.execute("ROLLBACK")
                        return {
                            "success": False,
                            "error": (
                                "This member is blacklisted from receiving positive "
                                "XP grants. Unblacklist the member before increasing "
                                "their XP. Nothing was changed."),
                        }
                # Tolerant on purpose: a database that predates the claim tables
                # has no claims to attribute, and a missing column must not turn a
                # routine member edit into a 500.
                before_ids: set[int] = set()
                try:
                    cursor = await db.execute(
                        "SELECT id FROM level_reward_claims "
                        "WHERE guild_id=? AND user_id=?", (guild_id, user_id))
                    before_ids = {r[0] for r in await cursor.fetchall()}
                except aiosqlite.Error:
                    before_ids = set()
                cursor = await db.execute(
                    "SELECT balance, diamonds FROM economy "
                    "WHERE guild_id=? AND user_id=?", (guild_id, user_id))
                wallet_before = await cursor.fetchone() or (0, 0)
                # Compared under the write lock, against the row this
                # transaction is about to overwrite. `expected` is None only
                # for a currency this request does not write.
                stale = [
                    f"{label} {int(current or 0)} (this form was opened at {expected})"
                    for label, current, expected in (
                        ("coins", wallet_before[0], expected_coins),
                        ("diamonds", wallet_before[1], expected_diamonds))
                    if expected is not None and int(current or 0) != expected]
                if stale:
                    await db.execute("ROLLBACK")
                    return {
                        "success": False, "stale": True,
                        "error": ("This member's wallet changed while the form "
                                  "was open: now " + ", ".join(stale) + ". "
                                  "Nothing was changed - reload the page and "
                                  "apply your edit to the current values."),
                    }
                # Preserve the stored diamonds when the caller did not send the
                # field. Resolved inside BEGIN IMMEDIATE, from the same row this
                # transaction overwrites, so a concurrent dashboard save cannot
                # make the preserved value stale.
                effective_diamonds = (int(wallet_before[1] or 0)
                                      if diamonds is None else diamonds)
                effective_coins = (int(wallet_before[0] or 0)
                                   if coins is None else coins)
                await db.execute("""
                    INSERT INTO levels (guild_id, user_id, xp, level)
                    VALUES (?,?,?,?)
                    ON CONFLICT(guild_id, user_id)
                    DO UPDATE SET xp=?, level=?
                """, (guild_id, user_id, xp, new_level, xp, new_level))
                await record_crossing(
                    db, guild_id, int(user_id), old_xp, xp, multipliers,
                    source=SOURCE_DASHBOARD, operation_id=operation_id)
                crossings: list[int] = []
                try:
                    cursor = await db.execute(
                        "SELECT id, reward_level FROM level_reward_claims "
                        "WHERE guild_id=? AND user_id=?", (guild_id, user_id))
                    crossings = sorted({r[1] for r in await cursor.fetchall()
                                        if r[0] not in before_ids})
                except aiosqlite.Error:
                    crossings = []
                # This form overwrites the wallet absolutely, with no ledger row,
                # so the row below is the ONLY record of what the balance was
                # before. It is captured rather than left to inference.
                await ops.record_xp_mutation(
                    guild_id=guild_id, user_id=int(user_id),
                    source=SOURCE_DASHBOARD, actor_id=actor_id,
                    reason=("dashboard member edit; wallet overwritten "
                            f"{wallet_before[0]}->{effective_coins} coins, "
                            f"{wallet_before[1]}->{effective_diamonds} diamonds"),
                    xp_before=old_xp, xp_after=xp,
                    level_before=calculate_level_from_xp(old_xp),
                    level_after=new_level, crossings=crossings,
                    operation_id=operation_id, db=db)
                await db.execute("""
                    INSERT INTO economy (guild_id, user_id, balance, diamonds)
                    VALUES (?,?,?,?)
                    ON CONFLICT(guild_id, user_id)
                    DO UPDATE SET balance=?, diamonds=?
                """, (guild_id, user_id, effective_coins, effective_diamonds,
                       effective_coins, effective_diamonds))
                await db.commit()
                return {"success": True, "coins": effective_coins,
                        "diamonds": effective_diamonds}
            except Exception:
                await db.execute("ROLLBACK")
                raise

    outcome = run_async(update())
    if not outcome.get("success"):
        # 409: the request conflicts with the member's recorded state and
        # nothing was written. The body is still JSON for the page's fetch().
        return jsonify(outcome), 409
    log_action(
        guild_id,
        f"Edited member {user_id}: xp={xp} coins={outcome.get('coins')} "
        f"diamonds={outcome.get('diamonds')}",
        "members", target_id=int(user_id) if user_id else None)
    return jsonify({"success": True})


# ── Embed template API ─────────────────────────────────────────────────────────

@app.route("/api/save-embed-template", methods=["POST"])
@require_page("embedbuilder")
def api_save_embed_template():
    guild_id = get_session_guild_id()
    data     = request.json
    name     = data.get("name", "").lower().strip()
    embed    = data.get("embed", {})
    if not name:
        return jsonify({"success": False, "error": "Name required"})

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT OR REPLACE INTO embed_templates (guild_id, name, data)
                VALUES (?,?,?)
            """, (guild_id, name, json.dumps(embed)))
            await db.commit()

    run_async(save())
    log_action(guild_id, f"Saved embed template '{name}'", "embedbuilder")
    return jsonify({"success": True})


@app.route("/api/embed-templates")
@require_page("embedbuilder")
def api_embed_templates():
    guild_id = get_session_guild_id()

    async def get():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT name FROM embed_templates WHERE guild_id=?", (guild_id,))
            return [r[0] for r in await cursor.fetchall()]

    return jsonify({"templates": run_async(get())})


@app.route("/api/embed-template/<n>", methods=["GET", "DELETE"])
@require_page("embedbuilder")
def api_embed_template(n: str):
    guild_id = get_session_guild_id()
    if request.method == "DELETE":
        async def delete():
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "DELETE FROM embed_templates WHERE guild_id=? AND name=?",
                    (guild_id, n))
                await db.commit()
        run_async(delete())
        return jsonify({"success": True})

    async def get():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT data FROM embed_templates WHERE guild_id=? AND name=?",
                (guild_id, n))
            row = await cursor.fetchone()
            return json.loads(row[0]) if row else None

    return jsonify({"template": run_async(get())})


# ── Trigger API ────────────────────────────────────────────────────────────────

@app.route("/api/save-trigger", methods=["POST"])
@require_page("triggers")
def api_save_trigger():
    guild_id = get_session_guild_id()
    data     = request.json

    # ADVISORY ONLY (2026-08-28): a trigger word that is also an alias used to
    # be rejected outright. It can't be: the router already settles it (an
    # alias claims only messages that *start* with that word, and only when the
    # word isn't a prefix command or custom command). Saving anyway is fine —
    # the save response says what will change, and the triggers page shows it.
    trigger_warnings = []
    trigger_words_raw = data.get("trigger_words", "")
    if trigger_words_raw:
        new_words = [w.strip().lower() for w in str(trigger_words_raw).split(",")
                     if w.strip()]

        async def alias_note_for_words():
            async with aiosqlite.connect(DB_PATH) as db:
                cursor = await db.execute("""
                    SELECT guild_id, command_name, aliases FROM command_toggles
                    WHERE (guild_id = ? OR guild_id = 0)
                      AND aliases IS NOT NULL AND aliases != '[]' AND aliases != ''
                """, (guild_id,))
                owners = {}
                for row_guild, cmd_name, aliases_json in await cursor.fetchall():
                    for alias in _json_word_list(aliases_json):
                        owners.setdefault(alias, (cmd_name, int(row_guild or 0)))
            out = []
            for word in new_words:
                owner = owners.get(word)
                if not owner:
                    continue
                cmd_name, row_guild = owner
                scope = ("on the global (guild 0) row" if row_guild == 0
                         else "in this server")
                out.append({
                    "kind": "alias",
                    "alias": word,
                    "message": (
                        f"'{word}' is an alias {scope} for /{cmd_name}. "
                        f"Messages that start with '{word}' run that command "
                        f"instead of this trigger; the trigger still answers "
                        f"everywhere else."),
                })
            return out

        trigger_warnings = run_async(alias_note_for_words())

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO triggers
                    (guild_id, trigger_words, response_text,
                     response_embed, response_type, match_type,
                     fuzzy_match, fuzzy_threshold, case_sensitive,
                     response_chance, cooldown_seconds,
                     allowed_channels, enabled)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)
            """, (
                guild_id,
                data.get("trigger_words"),
                data.get("response_text"),
                json.dumps(data.get("response_embed")) if data.get("response_embed") else None,
                data.get("response_type", "text"),
                data.get("match_type", "contains"),
                int(data.get("fuzzy_match", 0)),
                int(data.get("fuzzy_threshold", 80)),
                int(data.get("case_sensitive", 0)),
                int(data.get("response_chance", 100)),
                int(data.get("cooldown_seconds", 0)),
                json.dumps(data.get("allowed_channels", [])),
            ))
            await db.commit()

    run_async(save())
    log_action(guild_id, f"Added trigger: {data.get('trigger_words')}", "triggers")
    return jsonify({"success": True, "warnings": trigger_warnings})


@app.route("/api/delete-trigger/<int:trigger_id>", methods=["DELETE"])
@require_page("triggers")
def api_delete_trigger(trigger_id: int):
    guild_id = get_session_guild_id()

    async def delete():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM triggers WHERE id=? AND guild_id=?",
                (trigger_id, guild_id))
            await db.commit()

    run_async(delete())
    return jsonify({"success": True})


# ── Custom command API ─────────────────────────────────────────────────────────

@app.route("/api/save-custom-command", methods=["POST"])
@require_page("customcommands")
def api_save_custom_command():
    guild_id = get_session_guild_id()
    data     = request.json or {}

    raw_actions = data.get("actions", [])
    if not isinstance(raw_actions, list):
        return jsonify({"success": False, "error": "actions must be a list."}), 400

    from dashboard.utils.role_validation import validate_assignable_role
    for act in raw_actions:
        act_str = str(act or "").strip()
        if act_str.startswith(("add_role:", "remove_role:")):
            role_part = act_str.split(":", 1)[1].strip()
            if not role_part.isdigit() or int(role_part) <= 0:
                return jsonify({"success": False, "error": f"Invalid role ID in action '{act_str}'."}), 400
            valid, err = validate_assignable_role(guild_id, role_part)
            if not valid:
                return jsonify({"success": False, "error": err}), 400

    # ADVISORY ONLY, same reasoning as /api/save-trigger: the router decides
    # who answers, the dashboard explains. `enabled` is written here too, since
    # the bot now honours it (a row with enabled=0 is genuinely off — before
    # this, the column was ignored and "disabled" commands kept replying).
    trigger_warnings = []
    cc_token = normalize_aliases([data.get("trigger", "")])
    if cc_token:
        async def alias_note_for_token():
            async with aiosqlite.connect(DB_PATH) as db:
                cursor = await db.execute("""
                    SELECT guild_id, command_name, aliases FROM command_toggles
                    WHERE (guild_id = ? OR guild_id = 0)
                      AND aliases IS NOT NULL AND aliases != '[]' AND aliases != ''
                """, (guild_id,))
                owners = {}
                for row_guild, cmd_name, aliases_json in await cursor.fetchall():
                    for alias in _json_word_list(aliases_json):
                        owners.setdefault(alias, (cmd_name, int(row_guild or 0)))
            alias, row_guild = owners.get(cc_token[0], (None, None))
            if alias is None:
                return []
            return [{
                "kind": "alias",
                "alias": cc_token[0],
                "message": (
                    f"'{cc_token[0]}' is also an alias for /{alias} "
                    f"{'on the global (guild 0) row' if row_guild == 0 else 'in this server'}. "
                    f"They do not clash — '!{cc_token[0]}' runs this custom "
                    f"command, bare '{cc_token[0]}' runs /{alias} — but it is "
                    f"worth knowing, because aliases have no !-form."),
            }]

        trigger_warnings = run_async(alias_note_for_token())

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO custom_commands
                    (guild_id, trigger, allowed_roles, actions,
                     embed_title, embed_description, embed_color,
                     log_channel_id, same_channel, dm_member,
                     dm_message, requires_mention, requires_reason,
                     enabled)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                guild_id,
                data.get("trigger"),
                json.dumps(data.get("allowed_roles", [])),
                json.dumps(data.get("actions", [])),
                data.get("embed_title"),
                data.get("embed_description"),
                data.get("embed_color", "#ED4245"),
                data.get("log_channel_id"),
                int(bool(data.get("same_channel"))),
                int(bool(data.get("dm_member"))),
                data.get("dm_message"),
                int(bool(data.get("requires_mention", True))),
                int(bool(data.get("requires_reason", True))),
                int(bool(data.get("enabled", True))),
            ))
            await db.commit()

    run_async(save())
    log_action(guild_id, f"Added custom command: !{data.get('trigger')}",
               "customcommands")
    return jsonify({"success": True, "warnings": trigger_warnings})


@app.route("/api/delete-custom-command/<int:cmd_id>", methods=["DELETE"])
@require_page("customcommands")
def api_delete_custom_command(cmd_id: int):
    guild_id = get_session_guild_id()

    async def delete():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM custom_commands WHERE id=? AND guild_id=?",
                (cmd_id, guild_id))
            await db.commit()

    run_async(delete())
    return jsonify({"success": True})


# ── Reaction role API ──────────────────────────────────────────────────────────

@app.route("/api/save-rr-panel", methods=["POST"])
@require_page("reactionroles")
def api_save_rr_panel():
    guild_id = get_session_guild_id()
    data     = request.json or {}

    buttons = data.get("buttons", [])
    from dashboard.utils.role_validation import validate_assignable_role
    for btn in buttons:
        btn_role = btn.get("role") or btn.get("role_id")
        if btn_role:
            valid, err = validate_assignable_role(guild_id, btn_role)
            if not valid:
                return jsonify({"success": False, "error": f"Invalid Button Role ({btn_role}): {err}"}), 400

    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO rr_panels
                    (guild_id, title, description, color, channel_id, buttons,
                     exclusive, max_roles, require_confirmation, required_role)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (
                guild_id,
                data.get("title"),
                data.get("desc"),
                data.get("color"),
                data.get("channel"),
                json.dumps(buttons),
                int(data.get("exclusive", 0)),
                int(data.get("max_roles", 0)),
                int(bool(data.get("require_confirmation"))),
                data.get("required_role", ""),
            ))
            await db.commit()

    run_async(save())
    log_action(guild_id, f"Saved RR panel: {data.get('title')}", "reactionroles")
    return jsonify({"success": True})


@app.route("/api/rr-panels")
@require_page("reactionroles")
def api_rr_panels():
    guild_id = get_session_guild_id()

    async def get():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT id, title, buttons FROM rr_panels WHERE guild_id=? ORDER BY id DESC",
                (guild_id,))
            rows = await cursor.fetchall()
            return [{"id": r[0], "title": r[1],
                     "buttons": len(json.loads(r[2])) if r[2] else 0}
                    for r in rows]

    return jsonify({"panels": run_async(get())})

import os

if __name__ == "__main__":
    enforce_startup_encryption_config()
    port = int(os.getenv('PORT', 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
