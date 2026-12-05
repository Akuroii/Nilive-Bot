"""Encrypted server-side Discord OAuth2 token vault for the Dashboard.

Security invariants:
- Access and refresh tokens are encrypted at rest with MultiFernet using
  ``DASHBOARD_TOKEN_ENCRYPTION_KEYS`` (comma-separated, primary key first).
- Plaintext tokens, ciphertexts, and encryption keys are never written to
  Flask client-side cookies, logs, HTML, JavaScript, or API responses.
- Every token record is bound to both an opaque 256-bit ``oauth_session_id``
  and the authenticated Discord ``user_id``.
- Missing or invalid encryption key configuration fails closed
  (``TokenVaultConfigError``) and never falls back to plaintext or cookies.
- SQLite connections are never held open across external Discord HTTP calls.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import math
import os
import secrets
import sys
import threading
import time
from typing import Iterable

import aiosqlite
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
import requests

from dashboard.utils.async_utils import run_async

DISCORD_OAUTH_TOKEN_URL = "https://discord.com/api/v10/oauth2/token"

DEFAULT_OAUTH_SCOPES: tuple[str, ...] = ("identify", "guilds")
COMMAND_PERMISSIONS_OAUTH_SCOPE = "applications.commands.permissions.update"
COMMAND_PERMISSIONS_OAUTH_SCOPES: tuple[str, ...] = (
    "identify",
    "guilds",
    COMMAND_PERMISSIONS_OAUTH_SCOPE,
)

# Refresh proactively within 60s of expiry so callers do not hand a nearly-expired
# Bearer token to a downstream Discord API call.
TOKEN_REFRESH_LEEWAY_SECONDS = 60
DEFAULT_DISCORD_EXPIRES_IN = 60 * 60 * 24 * 7

# Cross-process race window when two OS processes simultaneously present the same
# single-use refresh_token to Discord: allow the winning process a brief moment to
# commit its rotated token row before the losing process treats 400 invalid_grant
# as terminal revocation.
_CROSS_PROCESS_REREAD_DELAYS: tuple[float, ...] = (0.04, 0.08)


class TokenVaultConfigError(RuntimeError):
    """Raised when DASHBOARD_TOKEN_ENCRYPTION_KEYS is missing or malformed."""


@dataclass(frozen=True)
class VaultTokenOutcome:
    """Result of loading/validating/refreshing a server-side OAuth token.

    ``__repr__`` and ``__str__`` intentionally redact token material so
    accidental logging or exception formatting never leaks a Bearer token.
    """

    ok: bool
    status: str
    user_id: int | None = None
    access_token: str | None = None
    scopes: frozenset[str] = frozenset()
    token_expires_at: int | None = None
    session_expires_at: int | None = None

    def __repr__(self) -> str:
        token_state = "<REDACTED>" if self.access_token else "None"
        scope_str = " ".join(sorted(self.scopes))
        return (
            f"VaultTokenOutcome(ok={self.ok!r}, status={self.status!r}, "
            f"user_id={self.user_id!r}, access_token={token_state}, "
            f"scopes={scope_str!r}, token_expires_at={self.token_expires_at!r})"
        )

    __str__ = __repr__


# Cached MultiFernet keyed strictly by SHA-256 digest of the configured env string
# (never storing raw keys in cache keys) so runtime/test rotation takes effect
# immediately without re-parsing on every call.
_CIPHER_LOCK = threading.Lock()
_CIPHER_CACHE: tuple[str, MultiFernet] | None = None

# Reference-counted per-session locks to coalesce concurrent in-process refreshes
# without leaking lock objects for expired/logged-out sessions.
_SESSION_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: dict[str, list[object]] = {}


@contextmanager
def _session_refresh_lock(oauth_session_id: str):
    with _SESSION_LOCKS_GUARD:
        entry = _SESSION_LOCKS.get(oauth_session_id)
        if entry is None:
            entry = [threading.Lock(), 0]
            _SESSION_LOCKS[oauth_session_id] = entry
        entry[1] = int(entry[1]) + 1  # type: ignore[arg-type]
        lock: threading.Lock = entry[0]  # type: ignore[assignment]
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _SESSION_LOCKS_GUARD:
            curr = _SESSION_LOCKS.get(oauth_session_id)
            if curr is not None:
                remaining = int(curr[1]) - 1  # type: ignore[arg-type]
                if remaining <= 0:
                    _SESSION_LOCKS.pop(oauth_session_id, None)
                else:
                    curr[1] = remaining


def _resolve_db_path(db_path: str | None = None) -> str:
    if db_path:
        return db_path
    import database
    return database.DB_PATH


def parse_encryption_keys(raw_keys: str | None = None) -> list[Fernet]:
    """Parse comma-separated Fernet keys; fail closed on missing/invalid config."""
    source = os.getenv("DASHBOARD_TOKEN_ENCRYPTION_KEYS", "") if raw_keys is None else raw_keys
    if not isinstance(source, str) or not source.strip():
        raise TokenVaultConfigError(
            "DASHBOARD_TOKEN_ENCRYPTION_KEYS is missing or empty."
        )

    parts = [part.strip() for part in source.split(",") if part.strip()]
    if not parts:
        raise TokenVaultConfigError(
            "DASHBOARD_TOKEN_ENCRYPTION_KEYS contains no usable keys."
        )

    fernets: list[Fernet] = []
    for idx, key_text in enumerate(parts, start=1):
        try:
            key_bytes = key_text.encode("ascii")
            fernets.append(Fernet(key_bytes))
        except (ValueError, TypeError, UnicodeEncodeError) as exc:
            # Never echo key_text in exception messages or logs.
            raise TokenVaultConfigError(
                f"DASHBOARD_TOKEN_ENCRYPTION_KEYS key #{idx} is invalid "
                "(expected 32-byte URL-safe base64 Fernet key)."
            ) from exc
    return fernets


def get_multifernet() -> MultiFernet:
    """Return a validated MultiFernet instance (primary encryption key first)."""
    global _CIPHER_CACHE
    raw = os.getenv("DASHBOARD_TOKEN_ENCRYPTION_KEYS", "")
    if not raw or not raw.strip():
        raise TokenVaultConfigError(
            "DASHBOARD_TOKEN_ENCRYPTION_KEYS is missing or empty."
        )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    with _CIPHER_LOCK:
        if _CIPHER_CACHE is not None and _CIPHER_CACHE[0] == digest:
            return _CIPHER_CACHE[1]
    cipher = MultiFernet(parse_encryption_keys(raw))
    with _CIPHER_LOCK:
        _CIPHER_CACHE = (digest, cipher)
    return cipher


def validate_token_encryption_config() -> None:
    """Validate DASHBOARD_TOKEN_ENCRYPTION_KEYS; raises TokenVaultConfigError."""
    get_multifernet()


def enforce_startup_encryption_config() -> None:
    """Fail closed when launching the Dashboard daemon without valid vault keys."""
    if os.getenv("DASHBOARD_DEMO_LOGIN", "").strip() == "1":
        return
    try:
        validate_token_encryption_config()
    except TokenVaultConfigError as exc:
        print("=" * 60)
        print(f"FATAL: {exc}")
        print("  -> OAuth access and refresh tokens must be encrypted at rest.")
        print("  -> Configure DASHBOARD_TOKEN_ENCRYPTION_KEYS with one or more")
        print("     comma-separated URL-safe base64 32-byte Fernet keys")
        print("     (primary key first; append older keys during rotation).")
        print("  -> Generate a key locally (do NOT commit it):")
        print("       python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"")
        print("=" * 60)
        sys.exit(1)


def encrypt_token_value(plaintext: str) -> str:
    """Encrypt a non-empty token string using the primary MultiFernet key."""
    if not isinstance(plaintext, str) or not plaintext.strip():
        raise ValueError("Cannot encrypt an empty OAuth token value.")
    cipher = get_multifernet()
    return cipher.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_token_value(ciphertext: str) -> str:
    """Decrypt a stored token string using MultiFernet (primary + older keys)."""
    if not isinstance(ciphertext, str) or not ciphertext.strip():
        raise InvalidToken("Empty ciphertext.")
    cipher = get_multifernet()
    try:
        raw_ct = ciphertext.encode("ascii")
        plaintext_bytes = cipher.decrypt(raw_ct)
        return plaintext_bytes.decode("utf-8")
    except InvalidToken:
        raise
    except (UnicodeError, ValueError, TypeError) as exc:
        raise InvalidToken("Malformed ciphertext.") from exc


def generate_oauth_session_id() -> str:
    """Mint an unpredictable 256-bit URL-safe opaque session identifier."""
    return secrets.token_urlsafe(32)


def normalize_scopes(
    scopes: str | Iterable[str] | None,
    *,
    fallback: str | Iterable[str] = (),
) -> str:
    """Normalize space-delimited or iterable OAuth scopes into a canonical string."""
    def _extract(val: str | Iterable[str] | None) -> list[str]:
        if val is None:
            return []
        raw_items = val.split() if isinstance(val, str) else list(val)
        seen: list[str] = []
        for item in raw_items:
            if not isinstance(item, str):
                continue
            for tok in item.split():
                clean = tok.strip()
                if clean and clean not in seen:
                    seen.append(clean)
        return seen

    tokens = _extract(scopes)
    if not tokens:
        tokens = _extract(fallback)
    return " ".join(tokens)


def parse_scope_set(scopes: str | Iterable[str] | None) -> frozenset[str]:
    normalized = normalize_scopes(scopes)
    return frozenset(normalized.split()) if normalized else frozenset()


def has_required_scopes(
    granted_scopes: str | Iterable[str] | None,
    required_scopes: str | Iterable[str] | None,
) -> bool:
    req = parse_scope_set(required_scopes)
    if not req:
        return True
    granted = parse_scope_set(granted_scopes)
    return req.issubset(granted)


def _next_updated_at(previous: int | None = None) -> int:
    now_ns = time.time_ns()
    if previous is not None and now_ns <= int(previous):
        return int(previous) + 1
    return now_ns


async def _store_oauth_tokens_async(
    *,
    oauth_session_id: str,
    user_id: int,
    encrypted_access_token: str,
    encrypted_refresh_token: str | None,
    scopes: str,
    token_expires_at: int,
    session_expires_at: int,
    updated_at: int,
    replace_oauth_session_id: str | None = None,
    db_path: str | None = None,
) -> None:
    target_db = _resolve_db_path(db_path)
    now_s = int(time.time())
    async with aiosqlite.connect(target_db) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        if replace_oauth_session_id and replace_oauth_session_id != oauth_session_id:
            await db.execute(
                """
                DELETE FROM dashboard_oauth_tokens
                WHERE oauth_session_id = ? AND user_id = ?
                """,
                (replace_oauth_session_id, int(user_id)),
            )
        await db.execute(
            """
            INSERT INTO dashboard_oauth_tokens (
                oauth_session_id,
                user_id,
                encrypted_access_token,
                encrypted_refresh_token,
                scopes,
                token_expires_at,
                session_expires_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(oauth_session_id) DO UPDATE SET
                user_id                 = excluded.user_id,
                encrypted_access_token  = excluded.encrypted_access_token,
                encrypted_refresh_token = excluded.encrypted_refresh_token,
                scopes                  = excluded.scopes,
                token_expires_at        = excluded.token_expires_at,
                session_expires_at      = excluded.session_expires_at,
                updated_at              = excluded.updated_at
            """,
            (
                oauth_session_id,
                int(user_id),
                encrypted_access_token,
                encrypted_refresh_token,
                scopes,
                int(token_expires_at),
                int(session_expires_at),
                int(updated_at),
            ),
        )
        await db.execute(
            "DELETE FROM dashboard_oauth_tokens WHERE session_expires_at <= ?",
            (now_s,),
        )
        await db.commit()


def store_oauth_tokens(
    *,
    user_id: int,
    access_token: str,
    refresh_token: str | None,
    scopes: str | Iterable[str] | None,
    expires_in: int | float | None,
    session_expires_at: int | float,
    replace_oauth_session_id: str | None = None,
    db_path: str | None = None,
) -> str:
    """Encrypt and persist a user's OAuth tokens; returns a fresh opaque session ID."""
    uid = int(user_id)
    if uid <= 0:
        raise ValueError("user_id must be a positive Discord snowflake.")
    if not isinstance(access_token, str) or not access_token.strip():
        raise ValueError("access_token must be a non-empty string.")

    # Fail closed before generating/writing anything if encryption keys are invalid.
    enc_access = encrypt_token_value(access_token.strip())
    enc_refresh = (
        encrypt_token_value(refresh_token.strip())
        if isinstance(refresh_token, str) and refresh_token.strip()
        else None
    )

    normalized_scopes = normalize_scopes(scopes, fallback=DEFAULT_OAUTH_SCOPES)
    now_s = int(time.time())
    try:
        ttl = int(expires_in) if expires_in is not None else DEFAULT_DISCORD_EXPIRES_IN
    except (TypeError, ValueError):
        ttl = DEFAULT_DISCORD_EXPIRES_IN
    ttl = max(1, ttl)

    token_exp = now_s + ttl
    sess_exp = max(now_s + 1, int(math.ceil(float(session_expires_at))))
    oauth_session_id = generate_oauth_session_id()

    run_async(
        _store_oauth_tokens_async(
            oauth_session_id=oauth_session_id,
            user_id=uid,
            encrypted_access_token=enc_access,
            encrypted_refresh_token=enc_refresh,
            scopes=normalized_scopes,
            token_expires_at=token_exp,
            session_expires_at=sess_exp,
            updated_at=_next_updated_at(),
            replace_oauth_session_id=replace_oauth_session_id,
            db_path=db_path,
        )
    )
    return oauth_session_id


async def _fetch_token_row_async(
    oauth_session_id: str,
    *,
    db_path: str | None = None,
) -> dict | None:
    target_db = _resolve_db_path(db_path)
    async with aiosqlite.connect(target_db) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        cursor = await db.execute(
            """
            SELECT oauth_session_id,
                   user_id,
                   encrypted_access_token,
                   encrypted_refresh_token,
                   scopes,
                   token_expires_at,
                   session_expires_at,
                   updated_at
            FROM dashboard_oauth_tokens
            WHERE oauth_session_id = ?
            """,
            (oauth_session_id,),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        cols = [d[0] for d in cursor.description]
        return dict(zip(cols, row))


async def _delete_token_row_async(
    oauth_session_id: str,
    user_id: int,
    *,
    expected_updated_at: int | None = None,
    db_path: str | None = None,
) -> int:
    target_db = _resolve_db_path(db_path)
    try:
        async with aiosqlite.connect(target_db) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            if expected_updated_at is None:
                cur = await db.execute(
                    """
                    DELETE FROM dashboard_oauth_tokens
                    WHERE oauth_session_id = ? AND user_id = ?
                    """,
                    (oauth_session_id, int(user_id)),
                )
            else:
                cur = await db.execute(
                    """
                    DELETE FROM dashboard_oauth_tokens
                    WHERE oauth_session_id = ? AND user_id = ? AND updated_at = ?
                    """,
                    (oauth_session_id, int(user_id), int(expected_updated_at)),
                )
            await db.commit()
            return cur.rowcount or 0
    except aiosqlite.OperationalError:
        # Gracefully tolerate cleanup before table creation in isolated tests.
        return 0


async def _cas_update_rotated_tokens_async(
    *,
    oauth_session_id: str,
    user_id: int,
    expected_updated_at: int,
    encrypted_access_token: str,
    encrypted_refresh_token: str | None,
    scopes: str,
    token_expires_at: int,
    new_updated_at: int,
    expected_encrypted_refresh_token: str | None = None,
    db_path: str | None = None,
) -> int:
    target_db = _resolve_db_path(db_path)
    async with aiosqlite.connect(target_db) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        if expected_encrypted_refresh_token is None:
            cur = await db.execute(
                """
                UPDATE dashboard_oauth_tokens
                SET encrypted_access_token  = ?,
                    encrypted_refresh_token = ?,
                    scopes                  = ?,
                    token_expires_at        = ?,
                    updated_at              = ?
                WHERE oauth_session_id = ? AND user_id = ? AND updated_at = ?
                """,
                (
                    encrypted_access_token,
                    encrypted_refresh_token,
                    scopes,
                    int(token_expires_at),
                    int(new_updated_at),
                    oauth_session_id,
                    int(user_id),
                    int(expected_updated_at),
                ),
            )
        else:
            cur = await db.execute(
                """
                UPDATE dashboard_oauth_tokens
                SET encrypted_access_token  = ?,
                    encrypted_refresh_token = ?,
                    scopes                  = ?,
                    token_expires_at        = ?,
                    updated_at              = ?
                WHERE oauth_session_id = ?
                  AND user_id = ?
                  AND updated_at = ?
                  AND encrypted_refresh_token = ?
                """,
                (
                    encrypted_access_token,
                    encrypted_refresh_token,
                    scopes,
                    int(token_expires_at),
                    int(new_updated_at),
                    oauth_session_id,
                    int(user_id),
                    int(expected_updated_at),
                    expected_encrypted_refresh_token,
                ),
            )
        await db.commit()
        return cur.rowcount or 0


async def _sync_session_expiry_async(
    oauth_session_id: str,
    user_id: int,
    session_expires_at: int,
    *,
    db_path: str | None = None,
) -> int:
    """Extend session_expires_at without mutating token-rotation version (updated_at)."""
    target_db = _resolve_db_path(db_path)
    try:
        async with aiosqlite.connect(target_db) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            cur = await db.execute(
                """
                UPDATE dashboard_oauth_tokens
                SET session_expires_at = MAX(session_expires_at, ?)
                WHERE oauth_session_id = ? AND user_id = ?
                """,
                (
                    int(session_expires_at),
                    oauth_session_id,
                    int(user_id),
                ),
            )
            await db.commit()
            return cur.rowcount or 0
    except aiosqlite.OperationalError:
        return 0


async def _cleanup_expired_tokens_async(
    *,
    now_s: int | None = None,
    db_path: str | None = None,
) -> int:
    target_db = _resolve_db_path(db_path)
    cutoff = int(time.time()) if now_s is None else int(now_s)
    try:
        async with aiosqlite.connect(target_db) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            cur = await db.execute(
                "DELETE FROM dashboard_oauth_tokens WHERE session_expires_at <= ?",
                (cutoff,),
            )
            await db.commit()
            return cur.rowcount or 0
    except aiosqlite.OperationalError:
        return 0


def delete_oauth_token(
    oauth_session_id: str | None,
    user_id: int | str | None,
    *,
    db_path: str | None = None,
) -> int:
    """Delete the vault record bound to (oauth_session_id, user_id)."""
    if not oauth_session_id or not isinstance(oauth_session_id, str):
        return 0
    try:
        uid = int(user_id) if user_id is not None else 0
    except (TypeError, ValueError):
        return 0
    if uid <= 0:
        return 0
    return run_async(_delete_token_row_async(oauth_session_id, uid, db_path=db_path))


def sync_oauth_session_expiry(
    oauth_session_id: str | None,
    user_id: int | str | None,
    new_session_expires_at: float | int,
    *,
    db_path: str | None = None,
) -> int:
    """Keep dashboard_oauth_tokens.session_expires_at synchronized with Flask session."""
    if not oauth_session_id or not isinstance(oauth_session_id, str):
        return 0
    try:
        uid = int(user_id) if user_id is not None else 0
        sess_exp = int(math.ceil(float(new_session_expires_at)))
    except (TypeError, ValueError):
        return 0
    if uid <= 0:
        return 0
    return run_async(
        _sync_session_expiry_async(oauth_session_id, uid, sess_exp, db_path=db_path)
    )


def cleanup_expired_oauth_tokens(
    *,
    now_s: int | None = None,
    db_path: str | None = None,
) -> int:
    """Delete any vault rows whose session_expires_at has passed."""
    return run_async(_cleanup_expired_tokens_async(now_s=now_s, db_path=db_path))


def _exchange_refresh_token_http(refresh_token: str) -> tuple[str, dict | None]:
    """Call Discord's OAuth2 token refresh endpoint without holding any DB lock.

    Returns ``(kind, payload)`` where ``kind`` is one of:
    - ``"ok"``: HTTP 200 with a valid ``access_token``
    - ``"revoked"``: HTTP 400 (``invalid_grant``) or HTTP 401
    - ``"transient"``: network timeout/error, 429 rate limit, or 5xx error
    """
    client_id = (os.getenv("DISCORD_CLIENT_ID") or "").strip()
    client_secret = (os.getenv("DISCORD_CLIENT_SECRET") or "").strip()
    if not client_id or not client_secret:
        try:
            from dashboard import auth as _auth_mod
            client_id = client_id or (_auth_mod.CLIENT_ID or "").strip()
            client_secret = client_secret or (_auth_mod.CLIENT_SECRET or "").strip()
        except Exception:
            pass
    if not client_id or not client_secret:
        return ("transient", None)

    try:
        resp = requests.post(
            DISCORD_OAUTH_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
    except requests.RequestException:
        return ("transient", None)

    if resp.status_code == 200:
        try:
            body = resp.json()
        except ValueError:
            return ("transient", None)
        if isinstance(body, dict) and isinstance(body.get("access_token"), str) and body["access_token"].strip():
            return ("ok", body)
        return ("transient", None)

    if resp.status_code in (400, 401):
        try:
            err_body = resp.json()
        except ValueError:
            return ("transient", None)
        if not isinstance(err_body, dict):
            return ("transient", None)
        err_code = err_body.get("error")
        # Only a parsed OAuth invalid_grant response proves the user's refresh
        # token is invalid/revoked; non-JSON proxy errors, invalid_client, or
        # unknown errors must never delete stored refresh tokens.
        if isinstance(err_code, str) and err_code.strip() == "invalid_grant":
            return ("revoked", None)
        return ("transient", None)

    return ("transient", None)


def _decrypt_and_validate_row(
    row: dict,
    *,
    expected_user_id: int,
    required_scopes: frozenset[str],
    now_s: int,
    db_path: str | None,
) -> tuple[VaultTokenOutcome | None, str | None, str | None]:
    """Validate ownership/expiry/scopes and decrypt row ciphertexts.

    Returns ``(terminal_outcome, plaintext_access, plaintext_refresh)``.
    If ``terminal_outcome`` is not ``None``, the caller should return it immediately.
    """
    row_sid = str(row["oauth_session_id"])
    row_uid = int(row["user_id"])
    if row_uid != expected_user_id:
        # Never expose or delete another user's token record.
        return (VaultTokenOutcome(ok=False, status="user_mismatch"), None, None)

    sess_exp = int(row["session_expires_at"])
    if sess_exp <= now_s:
        run_async(_delete_token_row_async(row_sid, row_uid, db_path=db_path))
        return (VaultTokenOutcome(ok=False, status="session_expired", user_id=row_uid), None, None)

    granted = parse_scope_set(row.get("scopes", ""))
    if required_scopes and not required_scopes.issubset(granted):
        return (
            VaultTokenOutcome(
                ok=False,
                status="insufficient_scope",
                user_id=row_uid,
                scopes=granted,
                token_expires_at=int(row["token_expires_at"]),
                session_expires_at=sess_exp,
            ),
            None,
            None,
        )

    try:
        access_pt = decrypt_token_value(row["encrypted_access_token"])
        enc_ref = row.get("encrypted_refresh_token")
        refresh_pt = decrypt_token_value(enc_ref) if enc_ref else None
    except InvalidToken:
        # Ciphertext tampered with or encrypted solely under a retired key.
        run_async(
            _delete_token_row_async(
                row_sid,
                row_uid,
                expected_updated_at=int(row["updated_at"]),
                db_path=db_path,
            )
        )
        return (VaultTokenOutcome(ok=False, status="decryption_failed", user_id=row_uid), None, None)

    return (None, access_pt, refresh_pt)


def get_valid_oauth_token(
    oauth_session_id: str | None,
    expected_user_id: int | str | None,
    *,
    required_scopes: str | Iterable[str] | None = None,
    force_refresh: bool = False,
    db_path: str | None = None,
) -> VaultTokenOutcome:
    """Load, validate, and (if expired) atomically refresh a stored OAuth token.

    Raises ``TokenVaultConfigError`` if ``DASHBOARD_TOKEN_ENCRYPTION_KEYS`` is
    missing or invalid (fail-closed).
    """
    # Validate encryption config up front — fail closed even before reading SQLite.
    get_multifernet()

    if not oauth_session_id or not isinstance(oauth_session_id, str):
        return VaultTokenOutcome(ok=False, status="missing")
    try:
        uid = int(expected_user_id) if expected_user_id is not None else 0
    except (TypeError, ValueError):
        return VaultTokenOutcome(ok=False, status="invalid_user")
    if uid <= 0:
        return VaultTokenOutcome(ok=False, status="invalid_user")

    req_scopes = parse_scope_set(required_scopes)
    now_s = int(time.time())

    row = run_async(_fetch_token_row_async(oauth_session_id, db_path=db_path))
    if not row:
        return VaultTokenOutcome(ok=False, status="missing")

    early_outcome, access_pt, _ = _decrypt_and_validate_row(
        row,
        expected_user_id=uid,
        required_scopes=req_scopes,
        now_s=now_s,
        db_path=db_path,
    )
    if early_outcome is not None:
        return early_outcome

    token_exp = int(row["token_expires_at"])
    if not force_refresh and token_exp > now_s + TOKEN_REFRESH_LEEWAY_SECONDS:
        return VaultTokenOutcome(
            ok=True,
            status="ok",
            user_id=uid,
            access_token=access_pt,
            scopes=parse_scope_set(row.get("scopes", "")),
            token_expires_at=token_exp,
            session_expires_at=int(row["session_expires_at"]),
        )

    initial_updated_at = int(row["updated_at"])

    # Serialize concurrent threads for this session, and handle cross-process races
    # via optimistic version checks + post-failure re-reads without holding SQLite
    # locks across the Discord HTTP call.
    with _session_refresh_lock(oauth_session_id):
        row = run_async(_fetch_token_row_async(oauth_session_id, db_path=db_path))
        if not row:
            return VaultTokenOutcome(ok=False, status="missing")

        now_s = int(time.time())
        recheck_outcome, access_pt, refresh_pt = _decrypt_and_validate_row(
            row,
            expected_user_id=uid,
            required_scopes=req_scopes,
            now_s=now_s,
            db_path=db_path,
        )
        if recheck_outcome is not None:
            return recheck_outcome

        curr_updated_at = int(row["updated_at"])
        curr_token_exp = int(row["token_expires_at"])
        # Another thread/process already refreshed this session while we waited.
        if curr_token_exp > now_s + TOKEN_REFRESH_LEEWAY_SECONDS and (
            not force_refresh or curr_updated_at != initial_updated_at
        ):
            return VaultTokenOutcome(
                ok=True,
                status="ok",
                user_id=uid,
                access_token=access_pt,
                scopes=parse_scope_set(row.get("scopes", "")),
                token_expires_at=curr_token_exp,
                session_expires_at=int(row["session_expires_at"]),
            )

        if not refresh_pt:
            if curr_token_exp > now_s and not force_refresh:
                return VaultTokenOutcome(
                    ok=True,
                    status="ok",
                    user_id=uid,
                    access_token=access_pt,
                    scopes=parse_scope_set(row.get("scopes", "")),
                    token_expires_at=curr_token_exp,
                    session_expires_at=int(row["session_expires_at"]),
                )
            run_async(
                _delete_token_row_async(
                    oauth_session_id,
                    uid,
                    expected_updated_at=curr_updated_at,
                    db_path=db_path,
                )
            )
            return VaultTokenOutcome(ok=False, status="reauth_required", user_id=uid)

        # External Discord HTTP call — NO SQLite connection or write lock is open here.
        refresh_kind, payload = _exchange_refresh_token_http(refresh_pt)

        if refresh_kind == "ok" and payload is not None:
            new_access_pt = payload["access_token"].strip()
            raw_new_refresh = payload.get("refresh_token")
            new_refresh_pt = (
                raw_new_refresh.strip()
                if isinstance(raw_new_refresh, str) and raw_new_refresh.strip()
                else refresh_pt
            )
            new_scopes_str = normalize_scopes(payload.get("scope"), fallback=row.get("scopes", ""))
            try:
                ttl = int(payload.get("expires_in", DEFAULT_DISCORD_EXPIRES_IN))
            except (TypeError, ValueError):
                ttl = DEFAULT_DISCORD_EXPIRES_IN
            new_token_exp = int(time.time()) + max(1, ttl)

            # Encrypt with primary key (#0) — automatically migrates rotated rows
            # from older keys onto the current primary key.
            orig_enc_refresh = row.get("encrypted_refresh_token")
            enc_new_access = encrypt_token_value(new_access_pt)
            enc_new_refresh = encrypt_token_value(new_refresh_pt) if new_refresh_pt else None
            next_ver = _next_updated_at(curr_updated_at)

            updated = run_async(
                _cas_update_rotated_tokens_async(
                    oauth_session_id=oauth_session_id,
                    user_id=uid,
                    expected_updated_at=curr_updated_at,
                    encrypted_access_token=enc_new_access,
                    encrypted_refresh_token=enc_new_refresh,
                    scopes=new_scopes_str,
                    token_expires_at=new_token_exp,
                    new_updated_at=next_ver,
                    db_path=db_path,
                )
            )
            if updated == 0:
                latest = run_async(_fetch_token_row_async(oauth_session_id, db_path=db_path))
                if not latest:
                    return VaultTokenOutcome(ok=False, status="missing")
                # Only retry if the row still belongs to this user, remains unexpired,
                # and proves the exact same encrypted_refresh_token is still persisted
                # (never overwriting a competing worker's newer token rotation).
                if (
                    isinstance(orig_enc_refresh, str)
                    and orig_enc_refresh
                    and int(latest["user_id"]) == uid
                    and int(latest["session_expires_at"]) > int(time.time())
                    and latest.get("encrypted_refresh_token") == orig_enc_refresh
                ):
                    retry_ver = _next_updated_at(int(latest["updated_at"]))
                    updated = run_async(
                        _cas_update_rotated_tokens_async(
                            oauth_session_id=oauth_session_id,
                            user_id=uid,
                            expected_updated_at=int(latest["updated_at"]),
                            encrypted_access_token=enc_new_access,
                            encrypted_refresh_token=enc_new_refresh,
                            scopes=new_scopes_str,
                            token_expires_at=new_token_exp,
                            new_updated_at=retry_ver,
                            expected_encrypted_refresh_token=orig_enc_refresh,
                            db_path=db_path,
                        )
                    )
                    if updated == 0:
                        latest = run_async(
                            _fetch_token_row_async(oauth_session_id, db_path=db_path)
                        )
                        if not latest:
                            return VaultTokenOutcome(ok=False, status="missing")

            if updated == 1:
                persisted_row = run_async(
                    _fetch_token_row_async(oauth_session_id, db_path=db_path)
                )
                sess_exp_out = (
                    int(persisted_row["session_expires_at"])
                    if persisted_row
                    else int(row["session_expires_at"])
                )
                new_scope_set = parse_scope_set(new_scopes_str)
                if req_scopes and not req_scopes.issubset(new_scope_set):
                    return VaultTokenOutcome(
                        ok=False,
                        status="insufficient_scope",
                        user_id=uid,
                        scopes=new_scope_set,
                        token_expires_at=new_token_exp,
                        session_expires_at=sess_exp_out,
                    )
                return VaultTokenOutcome(
                    ok=True,
                    status="refreshed",
                    user_id=uid,
                    access_token=new_access_pt,
                    scopes=new_scope_set,
                    token_expires_at=new_token_exp,
                    session_expires_at=sess_exp_out,
                )

            # Competing token rotation won: adopt the persisted rotated token pair.
            race_outcome, latest_access, _ = _decrypt_and_validate_row(
                latest,
                expected_user_id=uid,
                required_scopes=req_scopes,
                now_s=int(time.time()),
                db_path=db_path,
            )
            if race_outcome is not None:
                return race_outcome
            if int(latest["token_expires_at"]) > int(time.time()):
                return VaultTokenOutcome(
                    ok=True,
                    status="refreshed",
                    user_id=uid,
                    access_token=latest_access,
                    scopes=parse_scope_set(latest.get("scopes", "")),
                    token_expires_at=int(latest["token_expires_at"]),
                    session_expires_at=int(latest["session_expires_at"]),
                )
            return VaultTokenOutcome(ok=False, status="reauth_required", user_id=uid)

        if refresh_kind == "revoked":
            # Cross-process race recovery: if another OS worker won the refresh race
            # milliseconds ago, Discord rejects our duplicate refresh_token with 400
            # invalid_grant. Re-read SQLite (with brief backoff if still at old version)
            # before declaring the refresh token dead.
            latest = run_async(_fetch_token_row_async(oauth_session_id, db_path=db_path))
            for delay in _CROSS_PROCESS_REREAD_DELAYS:
                if latest is None or int(latest["updated_at"]) != curr_updated_at:
                    break
                time.sleep(delay)
                latest = run_async(_fetch_token_row_async(oauth_session_id, db_path=db_path))

            if latest is not None and int(latest["updated_at"]) != curr_updated_at:
                now_after = int(time.time())
                won_outcome, won_access, _ = _decrypt_and_validate_row(
                    latest,
                    expected_user_id=uid,
                    required_scopes=req_scopes,
                    now_s=now_after,
                    db_path=db_path,
                )
                if won_outcome is not None:
                    return won_outcome
                if int(latest["token_expires_at"]) > now_after:
                    return VaultTokenOutcome(
                        ok=True,
                        status="refreshed",
                        user_id=uid,
                        access_token=won_access,
                        scopes=parse_scope_set(latest.get("scopes", "")),
                        token_expires_at=int(latest["token_expires_at"]),
                        session_expires_at=int(latest["session_expires_at"]),
                    )

            run_async(
                _delete_token_row_async(
                    oauth_session_id,
                    uid,
                    expected_updated_at=curr_updated_at,
                    db_path=db_path,
                )
            )
            return VaultTokenOutcome(ok=False, status="reauth_required", user_id=uid)

        # Transient error (timeout / 429 / 5xx): keep stored refresh_token intact.
        now_after = int(time.time())
        if not force_refresh and curr_token_exp > now_after:
            return VaultTokenOutcome(
                ok=True,
                status="ok",
                user_id=uid,
                access_token=access_pt,
                scopes=parse_scope_set(row.get("scopes", "")),
                token_expires_at=curr_token_exp,
                session_expires_at=int(row["session_expires_at"]),
            )
        return VaultTokenOutcome(ok=False, status="refresh_transient_error", user_id=uid)


async def get_valid_oauth_token_async(
    oauth_session_id: str | None,
    expected_user_id: int | str | None,
    *,
    required_scopes: str | Iterable[str] | None = None,
    force_refresh: bool = False,
    db_path: str | None = None,
) -> VaultTokenOutcome:
    """Async wrapper delegating to a worker thread so _session_refresh_lock is shared."""
    return await asyncio.to_thread(
        get_valid_oauth_token,
        oauth_session_id,
        expected_user_id,
        required_scopes=required_scopes,
        force_refresh=force_refresh,
        db_path=db_path,
    )


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    enforce_startup_encryption_config()
