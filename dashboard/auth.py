import math
import os
import time
import secrets
import requests
from typing import Iterable
from flask import session, redirect, url_for
import aiosqlite
from database import DB_PATH
from dashboard.utils.async_utils import run_async
from dashboard.oauth_vault import (
    COMMAND_PERMISSIONS_OAUTH_SCOPE,
    COMMAND_PERMISSIONS_OAUTH_SCOPES,
    DEFAULT_OAUTH_SCOPES,
    TokenVaultConfigError,
    VaultTokenOutcome,
    cleanup_expired_oauth_tokens,
    delete_oauth_token,
    get_valid_oauth_token,
    has_required_scopes,
    normalize_scopes,
    store_oauth_tokens,
    sync_oauth_session_expiry,
    validate_token_encryption_config,
)

DISCORD_API   = "https://discord.com/api/v10"
CLIENT_ID     = os.getenv("DISCORD_CLIENT_ID")
CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET")
REDIRECT_URI  = os.getenv("DISCORD_REDIRECT_URI")

SESSION_DURATION_DEFAULT  = 60 * 60 * 24
SESSION_DURATION_REMEMBER = 60 * 60 * 24 * 7
OAUTH_STATE_MAX_AGE_SECONDS = 600

# Phase 0 Extension — Server Permission Gating (Sapphire-style)
DISCORD_PERMISSION_ADMINISTRATOR = 0x8
DISCORD_PERMISSION_MANAGE_GUILD  = 0x20


class BotMembershipStatus:
    INSTALLED           = "INSTALLED"            # HTTP 200: Confirmed member
    CONFIRMED_NO_ACCESS = "CONFIRMED_NO_ACCESS"  # Explicit Discord 10004 or 50001
    INDETERMINATE       = "INDETERMINATE"        # Rate limits, timeouts, 401, 5xx, or network drops


class GuildDiscoveryList(list):
    """List of Discord guild objects annotated with discovery health metadata."""

    def __init__(self, iterable=(), *, ok: bool = True, complete: bool = True,
                 status: str = "ok", http_status: int | None = None, error: str | None = None):
        super().__init__(iterable)
        self.ok = ok
        self.complete = complete
        self.status = status
        self.http_status = http_status
        self.error = error


class GuildDiscoverySet(set):
    """Set of Discord guild IDs annotated with discovery health metadata."""

    def __init__(self, iterable=(), *, ok: bool = True, complete: bool = True,
                 status: str = "ok", http_status: int | None = None, error: str | None = None):
        super().__init__(iterable)
        self.ok = ok
        self.complete = complete
        self.status = status
        self.http_status = http_status
        self.error = error


_MAX_GUILD_PAGES = 25
# SECURITY HARDENING: default narrowed from Administrator (8) to the
# specific permissions the bot actually uses (manage roles/channels,
# kick/ban/timeout, manage nicknames, manage messages, send/embed/
# attach, mention everyone, connect/speak). Only affects the invite
# link generated for servers that DON'T have the bot yet — already-
# installed servers are untouched. Still overridable via env if
# Administrator is ever wanted back.
_DEFAULT_BOT_PERMISSIONS = (
    0x10 | 0x2 | 0x4 | 0x400 | 0x800 | 0x2000 | 0x4000 | 0x8000
    | 0x10000 | 0x40 | 0x10000000 | 0x10000000000
)
BOT_INVITE_PERMISSIONS = os.getenv(
    "BOT_INVITE_PERMISSIONS", str(_DEFAULT_BOT_PERMISSIONS))


def clear_pending_oauth_flow() -> None:
    """Clear any pending OAuth state/step-up flow metadata from the Flask session."""
    session.pop("oauth_state", None)
    session.pop("oauth_issued_at", None)
    session.pop("oauth_intent", None)
    session.pop("oauth_expected_user_id", None)
    session.pop("oauth_preserve_guild_id", None)
    session.pop("oauth_remember", None)


def get_discord_oauth_url(remember: bool = False) -> str:
    # SECURITY FIX: OAuth `state` parameter was previously never
    # generated or checked — a login CSRF gap where an attacker could
    # pre-generate/replay an authorization request and bind a victim's
    # session to an attacker-controlled Discord account. A random
    # per-flow token is stored in the pre-auth session and must match
    # what Discord echoes back to /callback before any code exchange
    # happens (see verify_oauth_state below).
    #
    # BUGFIX, same change: "remember me" was already non-functional —
    # login.html wrote a `nero_remember` cookie nothing server-side
    # ever read, and `?remember=1` on /discord_login was silently
    # dropped since Discord's redirect back to /callback only ever
    # echoes `code` (and now `state`), not arbitrary extra params from
    # the original authorize request. The choice is now threaded
    # through the session alongside the state token so it actually
    # survives the round trip — see consume_oauth_remember below.
    clear_pending_oauth_flow()
    state = secrets.token_urlsafe(24)
    session["oauth_state"] = state
    session["oauth_issued_at"] = time.time()
    session["oauth_remember"] = bool(remember)
    session["oauth_intent"] = "login"
    client_id = os.getenv("DISCORD_CLIENT_ID") or CLIENT_ID
    redirect_uri = os.getenv("DISCORD_REDIRECT_URI") or REDIRECT_URI
    return (
        f"https://discord.com/oauth2/authorize"
        f"?client_id={client_id}"
        f"&redirect_uri={redirect_uri}"
        f"&response_type=code"
        f"&scope=identify+guilds"
        f"&state={state}"
    )


def get_discord_command_permissions_oauth_url(
    *,
    initiating_user_id: int,
    guild_id: int,
) -> str:
    """Build single-use step-up OAuth URL requesting command-permission update scope."""
    validate_token_encryption_config()
    uid = int(initiating_user_id)
    gid = int(guild_id)
    if uid <= 0 or gid <= 0:
        raise ValueError("initiating_user_id and guild_id must be positive integers.")
    clear_pending_oauth_flow()
    state = secrets.token_urlsafe(24)
    session["oauth_state"] = state
    session["oauth_issued_at"] = time.time()
    session["oauth_intent"] = "command_permissions"
    session["oauth_expected_user_id"] = uid
    session["oauth_preserve_guild_id"] = gid
    client_id = os.getenv("DISCORD_CLIENT_ID") or CLIENT_ID
    redirect_uri = os.getenv("DISCORD_REDIRECT_URI") or REDIRECT_URI
    scope_param = "+".join(COMMAND_PERMISSIONS_OAUTH_SCOPES)
    return (
        f"https://discord.com/oauth2/authorize"
        f"?client_id={client_id}"
        f"&redirect_uri={redirect_uri}"
        f"&response_type=code"
        f"&scope={scope_param}"
        f"&state={state}"
    )


def verify_oauth_state(returned_state: str | None) -> bool:
    """
    Call from /callback before exchanging the code. Consumes the
    stored state and issuance timestamp (single-use, max 600s TTL) so
    a replayed or stale callback URL can't be reused. Returns False on
    any mismatch, missing state, or expired TTL.
    """
    expected = session.pop("oauth_state", None)
    raw_issued_at = session.pop("oauth_issued_at", None)
    if (
        not isinstance(expected, str)
        or not expected
        or not isinstance(returned_state, str)
        or not returned_state
    ):
        return False
    if not secrets.compare_digest(expected, returned_state):
        return False
    if raw_issued_at is None:
        return False
    try:
        issued_at = float(raw_issued_at)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(issued_at):
        return False
    age = time.time() - issued_at
    return -5.0 <= age <= OAUTH_STATE_MAX_AGE_SECONDS


def consume_oauth_remember() -> bool:
    """Pops the remember-me choice stashed by get_discord_oauth_url()."""
    return bool(session.pop("oauth_remember", False))


def consume_oauth_flow_context(returned_state: str | None) -> dict:
    """Atomically consume single-use OAuth state and step-up flow context."""
    state_ok = verify_oauth_state(returned_state)
    raw_intent = session.pop("oauth_intent", None)
    raw_expected_uid = session.pop("oauth_expected_user_id", None)
    raw_preserve_gid = session.pop("oauth_preserve_guild_id", None)
    remember = consume_oauth_remember()
    try:
        expected_uid = int(raw_expected_uid) if raw_expected_uid is not None else None
        if expected_uid is not None and expected_uid <= 0:
            expected_uid = None
    except (TypeError, ValueError):
        expected_uid = None
    try:
        preserve_gid = int(raw_preserve_gid) if raw_preserve_gid is not None else None
        if preserve_gid is not None and preserve_gid <= 0:
            preserve_gid = None
    except (TypeError, ValueError):
        preserve_gid = None

    if raw_intent == "login":
        context_valid = expected_uid is None and preserve_gid is None
    elif raw_intent == "command_permissions":
        context_valid = expected_uid is not None and preserve_gid is not None
    else:
        context_valid = False

    return {
        "state_valid": bool(state_ok and context_valid),
        "context_valid": context_valid,
        "intent": raw_intent,
        "expected_user_id": expected_uid,
        "preserve_guild_id": preserve_gid,
        "remember": remember,
    }


def exchange_code(code: str) -> dict | None:
    client_id = os.getenv("DISCORD_CLIENT_ID") or CLIENT_ID
    client_secret = os.getenv("DISCORD_CLIENT_SECRET") or CLIENT_SECRET
    redirect_uri = os.getenv("DISCORD_REDIRECT_URI") or REDIRECT_URI
    try:
        r = requests.post(
            f"{DISCORD_API}/oauth2/token",
            data={
                "client_id":     client_id,
                "client_secret": client_secret,
                "grant_type":    "authorization_code",
                "code":          code,
                "redirect_uri":  redirect_uri,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def fetch_discord_user(access_token: str) -> dict | None:
    try:
        r = requests.get(
            f"{DISCORD_API}/users/@me",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def _fetch_paginated_guilds(auth_header: str, log_label: str) -> GuildDiscoveryList:
    """
    Bounded pagination over GET /users/@me/guilds (limit=200 + after=<last_id>).
    Continues until an empty page ([]) is received rather than stopping on a
    non-empty page with fewer than 200 items, while respecting _MAX_GUILD_PAGES
    and detecting repeated or cycling cursors without assuming numeric Snowflake
    ordering. Preserves whether an empty return is genuine (HTTP 200 []) vs a
    failed/rate-limited, cursor-cycled, or page-cap-truncated Discord request so
    callers never confuse incomplete results with confirmed guild absence.
    """
    guilds: list[dict] = []
    seen_guild_ids: set[str] = set()
    seen_cursors: set[str] = set()
    headers = {"Authorization": auth_header}
    params: dict = {"limit": 200}
    reached_end = False
    stop_error: str | None = None
    try:
        for _ in range(_MAX_GUILD_PAGES):
            r = requests.get(
                f"{DISCORD_API}/users/@me/guilds",
                headers=headers,
                params=params,
                timeout=10,
            )
            if r.status_code != 200:
                status = (
                    "unauthorized" if r.status_code in (401, 403)
                    else "rate_limited" if r.status_code == 429
                    else "discord_error"
                )
                return GuildDiscoveryList(
                    [],
                    ok=False,
                    complete=False,
                    status=status,
                    http_status=r.status_code,
                    error=f"Discord HTTP {r.status_code}",
                )
            page = r.json()
            if not isinstance(page, list):
                return GuildDiscoveryList([], ok=False, complete=False, status="malformed", error="Malformed guilds list")
            if not page:
                reached_end = True
                break
            valid_page: list[tuple[str, dict]] = []
            for g in page:
                if not isinstance(g, dict):
                    return GuildDiscoveryList([], ok=False, complete=False, status="malformed", error="Malformed guild entry")
                gid_raw = str(g.get("id", "")).strip()
                if not gid_raw.isascii() or not gid_raw.isdigit():
                    return GuildDiscoveryList([], ok=False, complete=False, status="malformed", error="Invalid guild id")
                valid_page.append((gid_raw, g))
            for gid_raw, g in valid_page:
                if gid_raw not in seen_guild_ids:
                    seen_guild_ids.add(gid_raw)
                    guilds.append(g)
            next_after = valid_page[-1][0]
            if next_after in seen_cursors:
                stop_error = f"Guild pagination stopped due to repeated/cycled cursor after={next_after}"
                break
            seen_cursors.add(next_after)
            params["after"] = next_after

        if not reached_end:
            return GuildDiscoveryList(
                guilds,
                ok=False,
                complete=False,
                status="truncated",
                http_status=200,
                error=stop_error or f"Guild pagination stopped at {_MAX_GUILD_PAGES} pages without reaching end of list",
            )
        return GuildDiscoveryList(guilds, ok=True, complete=True, status="ok", http_status=200)
    except Exception as exc:
        print(f"[AUTH] {log_label} error: {type(exc).__name__}")
        return GuildDiscoveryList([], ok=False, complete=False, status="network_error", error=type(exc).__name__)


def fetch_discord_guilds(access_token: str) -> GuildDiscoveryList:
    token = (access_token or "").strip()
    if not token:
        return GuildDiscoveryList([], ok=False, complete=False, status="missing_token", error="OAuth access token missing")
    return _fetch_paginated_guilds(f"Bearer {token}", "fetch_discord_guilds")


def guild_permissions_can_manage_server(permissions) -> bool:
    """
    Checks if Discord permissions include ADMINISTRATOR (0x8) or
    MANAGE_GUILD (0x20). Used exclusively for server discovery and
    bot invitation eligibility in the server picker.
    """
    try:
        perm_int = int(permissions)
    except (TypeError, ValueError):
        return False
    return perm_int >= 0 and bool(perm_int & (DISCORD_PERMISSION_ADMINISTRATOR | DISCORD_PERMISSION_MANAGE_GUILD))


def guild_permissions_include_admin(permissions) -> bool:
    """
    Legacy helper maintained for backward compatibility. Checks only
    ADMINISTRATOR (0x8).
    """
    try:
        perm_int = int(permissions)
    except (TypeError, ValueError):
        return False
    return perm_int >= 0 and bool(perm_int & DISCORD_PERMISSION_ADMINISTRATOR)


def fetch_discord_bot_guilds() -> GuildDiscoverySet:
    """
    Phase 0 Extension. Returns the set of guild IDs the bot is
    currently a member of, read via the BOT token, annotated with
    .ok / .complete / .status / .error so callers can distinguish a genuine
    complete result from a missing token, failed request, or truncated list.
    """
    full = fetch_bot_guilds_full()
    return GuildDiscoverySet(
        (int(g["id"]) for g in full),
        ok=getattr(full, "ok", True),
        complete=getattr(full, "complete", True),
        status=getattr(full, "status", "ok"),
        http_status=getattr(full, "http_status", None),
        error=getattr(full, "error", None),
    )


async def fetch_bot_guilds_full_async() -> GuildDiscoveryList:
    """
    Full guild objects (id, name, icon, ...) the bot is currently a member of.
    Sourced strictly from the local bot_guilds table, authoritatively synchronized by the
    Gateway bot process: zero Discord REST calls. The readiness flag and the rows come from
    one read transaction. ASYNC so coroutines running on the dashboard loop can await it;
    synchronous Flask code uses fetch_bot_guilds_full().
    """
    from database import get_bot_guilds_snapshot

    try:
        synced, stored = await get_bot_guilds_snapshot()
        if synced:
            return GuildDiscoveryList(stored, ok=True, complete=True, status="ok", http_status=200)
        if stored:
            # Table has rows from previous run; return with sync pending
            return GuildDiscoveryList(stored, ok=True, complete=False, status="sync_pending", http_status=200)
        return GuildDiscoveryList([], ok=False, complete=False, status="sync_pending", error="Bot synchronization pending")
    except Exception as e:
        print(f"[AUTH] Error querying local bot_guilds: {e}")
        return GuildDiscoveryList([], ok=False, complete=False, status="db_error", error=f"Database error: {type(e).__name__}")


def fetch_bot_guilds_full() -> GuildDiscoveryList:
    """Synchronous wrapper for Flask request threads. Never call it from a coroutine
    (run_async from the loop thread would deadlock): await fetch_bot_guilds_full_async()."""
    return run_async(fetch_bot_guilds_full_async())


def check_bot_guild_membership(guild_id: int) -> str:
    """
    Conservative tri-state membership check. Sourced strictly from the local
    atomic bot_guilds check. Zero Discord REST requests.
    """
    from database import check_bot_guild_access_atomic, GuildAccessState

    try:
        state = run_async(check_bot_guild_access_atomic(guild_id))
        if state == GuildAccessState.INSTALLED:
            return BotMembershipStatus.INSTALLED
        elif state == GuildAccessState.CONFIRMED_NO_ACCESS:
            return BotMembershipStatus.CONFIRMED_NO_ACCESS
        else:
            return BotMembershipStatus.INDETERMINATE
    except Exception as e:
        print(f"[AUTH] Error checking local bot guild membership: {e}")
        return BotMembershipStatus.INDETERMINATE


def bot_is_in_guild(guild_id: int) -> bool:
    """
    Single-guild membership check via BOT token. Returns True only when
    confirmed installed (HTTP 200).
    """
    return check_bot_guild_membership(guild_id) == BotMembershipStatus.INSTALLED


def get_bot_invite_url(guild_id: int) -> str:
    """
    Phase 0 Extension. Builds a bot-invite OAuth2 URL locked to one
    guild (disable_guild_select=true) so clicking "Invite Bot" from
    the dashboard can't accidentally add the bot to the wrong
    server. Uses the bot+applications.commands scopes DEBUG_GUIDE.md
    already documents as required.
    """
    client_id = os.getenv("DISCORD_CLIENT_ID") or CLIENT_ID
    perms = os.getenv("BOT_INVITE_PERMISSIONS") or BOT_INVITE_PERMISSIONS
    return (
        f"https://discord.com/api/oauth2/authorize"
        f"?client_id={client_id}"
        f"&guild_id={guild_id}"
        f"&disable_guild_select=true"
        f"&permissions={perms}"
        f"&scope=bot+applications.commands"
    )


def create_session(user: dict, remember_me: bool = False):
    duration = SESSION_DURATION_REMEMBER if remember_me else SESSION_DURATION_DEFAULT
    session.pop("access_token", None)
    session.pop("oauth_session_id", None)
    clear_pending_oauth_flow()
    session.permanent = remember_me
    session["user"] = {
        "id":       user.get("id"),
        "username": user.get("username"),
        "avatar":   user.get("avatar"),
    }
    session["expires_at"]  = time.time() + duration
    session["remember_me"] = remember_me
    # SECURITY FIX (Critical, this pass): dashboard had zero CSRF
    # protection — every state-changing route relied solely on the
    # session cookie. Minting a random per-session token here, checked
    # against the X-CSRF-Token header on every non-GET /api/* request
    # (see dashboard/api.py before_request hook), closes that gap for
    # every fetch()/htmx-driven action without touching each route.
    session["csrf_token"] = secrets.token_hex(16)


def _cleanup_current_session_oauth_token(*, sweep_expired: bool = False) -> None:
    oauth_sid = session.get("oauth_session_id")
    user_obj = session.get("user")
    raw_uid = user_obj.get("id") if isinstance(user_obj, dict) else None
    if oauth_sid and raw_uid is not None:
        delete_oauth_token(oauth_sid, raw_uid)
    if sweep_expired:
        cleanup_expired_oauth_tokens()


def is_session_valid() -> bool:
    if "user" not in session:
        return False
    if time.time() > session.get("expires_at", 0):
        _cleanup_current_session_oauth_token(sweep_expired=True)
        session.clear()
        return False
    return True


def refresh_session_if_needed():
    if not session.get("remember_me"):
        return
    remaining = session.get("expires_at", 0) - time.time()
    if remaining < 60 * 60 * 24 * 3:
        new_expires_at = time.time() + SESSION_DURATION_REMEMBER
        session["expires_at"] = new_expires_at
        oauth_sid = session.get("oauth_session_id")
        uid = current_user_id()
        if oauth_sid and uid:
            sync_oauth_session_expiry(oauth_sid, uid, new_expires_at)


def clear_session():
    _cleanup_current_session_oauth_token(sweep_expired=False)
    session.clear()


def get_session_discovery_token() -> str:
    """Resolve user Bearer token for non-privileged server-discovery routes.

    Vault-backed sessions (``oauth_session_id`` present) NEVER fall back to
    legacy ``session["access_token"]``. Only pre-deployment sessions lacking
    ``oauth_session_id`` use the temporary read-only cookie fallback.
    """
    oauth_sid = session.get("oauth_session_id")
    if oauth_sid:
        # Scrub any lingering pre-upgrade cookie field once a session is vault-bound.
        session.pop("access_token", None)
        uid = current_user_id()
        if not uid:
            return ""
        outcome = get_valid_oauth_token(
            oauth_sid,
            uid,
            required_scopes=DEFAULT_OAUTH_SCOPES,
        )
        if outcome.ok and outcome.access_token:
            return outcome.access_token
        if outcome.status in ("missing", "session_expired", "reauth_required", "decryption_failed"):
            session.pop("oauth_session_id", None)
        return ""

    legacy_token = session.get("access_token")
    return legacy_token.strip() if isinstance(legacy_token, str) else ""


def require_privileged_oauth_token(
    required_scopes: str | Iterable[str] = COMMAND_PERMISSIONS_OAUTH_SCOPES,
    *,
    force_refresh: bool = False,
) -> VaultTokenOutcome:
    """Resolve a strictly server-side, user-bound, scope-verified OAuth token.

    Never reads or accepts legacy ``session["access_token"]``.
    """
    validate_token_encryption_config()
    if not is_session_valid():
        return VaultTokenOutcome(ok=False, status="unauthenticated")
    uid = current_user_id()
    if not uid:
        return VaultTokenOutcome(ok=False, status="unauthenticated")
    oauth_sid = session.get("oauth_session_id")
    if not oauth_sid or not isinstance(oauth_sid, str):
        return VaultTokenOutcome(
            ok=False,
            status="legacy_session_unprivileged",
            user_id=uid,
        )
    return get_valid_oauth_token(
        oauth_sid,
        uid,
        required_scopes=required_scopes,
        force_refresh=force_refresh,
    )


def login_required(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        if not is_session_valid():
            return redirect(url_for("login"))
        refresh_session_if_needed()
        return f(*args, **kwargs)
    return decorated


async def _get_user_level_async(guild_id: int, user_id: int) -> str | None:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("""
            SELECT permission_level FROM dashboard_users
            WHERE guild_id = ? AND user_id = ? AND enabled = 1
        """, (guild_id, user_id))
        row = await cursor.fetchone()
    return row[0] if row else None


def get_current_user_level(guild_id: int) -> str | None:
    user = session.get("user")
    if not user:
        return None
    return run_async(_get_user_level_async(guild_id, int(user["id"])))


def current_user_id() -> int | None:
    user = session.get("user")
    return int(user["id"]) if user else None


def current_user() -> dict | None:
    return session.get("user")
