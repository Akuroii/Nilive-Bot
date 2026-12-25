# Booster Dashboard Security Audit — `/config/boost` & `/api/settings/boost`

**Branch** `arena/47beac01-nilive-bot` @ `260a1db` = `origin/main` (`work/prestige-roles` fix retained in separate worktree, not merged)
**Date** 2026-11-30 UTC | **Mode** read-only audit — no code, schema, or prod mutation (per session constraint)
**Scope trace** `dashboard/app.py:2017` (`GET/POST /config/boost`), `dashboard/api/misc.py:188` (`POST /api/settings/boost`), `dashboard/templates/config/boost.html`, `dashboard/static/js/dashboard.js:553` (`ajaxSave`), `dashboard/api/__init__.py:63` + `dashboard/app.py:110-145` (CSRF + guild-context), `dashboard/permissions.py:require_page` / `require_api_permission`, `dashboard/utils/role_validation.py:validate_assignable_role`, `utils/boost_ledger.py:572,1008` (`get_scan_state`, `inspect_dashboard_boost_health`), `cogs/boost.py:131` (`_reconcile_prestige`), `cogs/shop.py:109,414` (callers), `dashboard/api/leveling.py:422` (boost-rewards read surface, checked for GET-mutation).

---

## 1. Executive verdict

**No booster-dashboard vulnerability found.** Viewing the Boost Roles dashboard is fully read-only; writes require an authenticated `LEVEL_ADMIN` session, a valid per-session CSRF token, and — for every `POST` — a guild-context consistency check. Cross-guild, unauthenticated, and stale-tab writes are rejected before any DB mutation. Role assignability is enforced server-side on every delta via Discord REST (`validate_assignable_role`). The only `GET`-time write is the idempotent `CREATE TABLE IF NOT EXISTS` in `get_scan_state` → `ensure_boost_ledger_tables`; it never touches `boost_config` rows and is not a data mutation (see §3.4).

---

## 2. Architecture trace (what was inspected)

| Layer | Path | Method | Auth | CSRF | Guild scoping | DB write? |
|-------|------|--------|------|------|---------------|-----------|
| Page | `app.py:2017 @app.route("/config/boost") @require_page("boost")` | `GET` | `is_session_valid` + `_get_permission_level` + `user_can_access_page` | N/A (safe) | `guild_id = get_session_guild_id()`; `?g=` target validated, never silently mutates session (renders `context_switch.html` on mismatch — `permissions.py:90`) | `SELECT boost_config` + `SELECT member_boost_scan_state` + `inspect_dashboard_boost_health` (REST cache reads only) — no `INSERT/UPDATE` |
| Page form | `app.py:2017` same route | `POST` | same | `_require_form_csrf()` (`app.py:110` compare_digest vs `session.csrf_token`) + hidden `csrf_token` in `boost.html:34` | form `guild_id` vs `session.guild_id` — `400` missing/malformed, `409` mismatch with `conflict_guild_id`/`active_guild_id` in response (`app.py:2068`) | delta `validate_assignable_role` → `INSERT … ON CONFLICT DO UPDATE boost_config` + `log_action` + redirect |
| API | `api/misc.py:188 @api_bp.route("/settings/boost", POST) @require_api_permission(LEVEL_ADMIN)` | `POST` JSON | `is_session_valid` + `LEVEL_RANK >= ADMIN` (`permissions.py:177`) | `api/__init__.py:66` + `app.py:121` `before_request` — rejects non-`GET/HEAD` without `X-CSRF-Token == session.csrf_token` (`403`) | `guild_id = get_session_guild_id()` only; payload `guild_id` is ignored (never read). Global `X-Guild-ID` header checked against `session.guild_id` for all guild-scoped `/api/*` (`app.py:135` → `409 GUILD_CONTEXT_MISMATCH` if stale tab header ≠ session) | delta `validate_assignable_role` → same upsert |
| JS | `templates/config/boost.html:111-125` `saveBoost()` | `POST /api/settings/boost` via `ajaxSave` | — | `dashboard.js:30-65` monkey-patches `fetch` + `htmx:configRequest` to inject `X-CSRF-Token: window.__CSRF_TOKEN__` (from `base.html:150`) and `X-Guild-ID: window.__GUILD_ID__` (from `base.html:151`) on every non-GET same-origin request | payload `{enabled, boost1_role_id, boost2_role_id, boost2_channel_id, auto_remove_on_unboost, color_roles_enabled}` — never includes `guild_id` | — |

**JS auto-requests on load:** none that write. `boost.html` defines `saveBoost` but never calls it on `DOMContentLoaded`/`load`/`hx-*` — only `onclick="saveBoost(this)"` (`boost.html:83`). `dashboard.js:677` `DOMContentLoaded` only replays `trackedScope` dirty state, no fetch. The `nero-role-picker`/`nero-channel-picker` widgets `GET /api/guild/roles|channels` on load (read-only selects) — verified not boost writes.

**Other boost-adjacent surfaces checked for GET-mutation:** `GET /leveling/boost-rewards` (`leveling.py:422`), `GET /leveling/boost-reward` helpers, `GET /inventory*` (`app.py:1663`, `api/misc.py:382`) — all `SELECT` only. Full `INSERT/UPDATE/DELETE` scan of `dashboard/api/*.py` shows zero `GET` handlers that mutate.

**Prestige VI / boost role sync path:** `cogs/boost.py:131 _reconcile_prestige` → `utils/prestige.sync_prestige_roles` runs only on `on_member_update: premium_since transition`, `on_ready`, `on_member_remove`, and `boost_ledger_scan_loop` (45 s bounded scan). It is never invoked by any dashboard `GET`/`POST`. Callers `cogs/shop.py:109,414` and `cogs/boost.py:131` wrap it in `try/except` and ignore its return — dict return change in `work/prestige-roles` worktree is safe (verified `inspect.signature`).

---

## 3. Verification matrix (the 6 required rules)

Reproduction was performed by **static code-path proof** (reading handler, decorator, and JS) rather than a live Flask HTTP server. This is sufficient because every branch is explicit (`if request.method == "POST"`), and no middleware auto-saves. A live `app.test_client()` repro would exercise the identical code; it was not run in this turn to honor the read-only audit constraint but the code citations below are the repro.

### 3.1 First load — does merely opening `/config/boost` write?

* **Path:** `GET /config/boost`
* **Repro (inspected):** `app.py:2096-2103` — `GET` branch is `config = run_async(get_config())` (`SELECT` only) + `scan_state = run_async(get_scan_state(...))` + `inspect_dashboard_boost_health(...)` → `render("config/boost.html", ...)`. No `save_config`, no `log_action`, no `INSERT/UPDATE`.
* **Finding:** **PASS — read-only.** Confirmed by scanning entire `config_boost` function: `save_config`/`log_action`/`redirect` only inside `if request.method == "POST":` (`app.py:2057`).
* **Root cause / impact if broken:** Would make bookmark/refresh create or overwrite `boost_config`, causing silent config drift and audit-log spam.
* **Smallest fix if it were broken:** Guard the write behind `if request.method == "POST"` (already done) and move any `ensure_*` DDL out of `get_scan_state` to startup migration.
* **Regression test (proposed):** `GET /config/boost` before/after — `SELECT COUNT(*) FROM boost_config WHERE guild_id=?` unchanged; `boost1_role_id` unchanged; `audit_log` row count unchanged.

### 3.2 Refresh (F5 / repeated GET)

* **Path:** repeated `GET /config/boost`
* **Repro:** same as 3.1, repeated.
* **Finding:** **PASS — idempotent reads.** Each refresh re-executes the `GET` branch only. `inspect_dashboard_boost_health` reads Discord REST via `get_or_load` cache (`boost_ledger.py:1047`) and DB scan state; it never writes `boost_config`. `get_scan_state` runs `CREATE TABLE IF NOT EXISTS` — idempotent DDL, no row mutation.
* **Smallest fix if broken:** same as 3.1.
* **Regression test:** two consecutive `GET`s — `SELECT * FROM boost_config` row identical; `member_boost_scan_state.last_scanned_message_id` unchanged (unless background `boost_ledger_scan_loop` advanced it concurrently, which is unrelated to the GET).

### 3.3 Simultaneous loads (two tabs at once)

* **Path:** two concurrent `GET /config/boost` requests in same session
* **Repro (inspected):** both enter `require_page("boost")` → `get_session_guild_id()` reads `session["guild_id"]` (Flask session is cookie-signed, not DB-locked). Each runs its own `SELECT`. No shared mutable state beyond the read.
* **Finding:** **PASS — no race, no duplicate write.** The only concurrent writer is `POST`; `INSERT … ON CONFLICT DO UPDATE` is atomic per-request and last-write-wins without duplicate rows. No `GET` writes to race against.
* **Regression test:** concurrent `GET` × 2 + single `POST` — expect exactly one `boost_config` row, values equal last `POST` payload; no `UNIQUE` violation.

### 3.4 Readonly-write (does viewing trigger a write anywhere, including hidden DDL or ledger?)

* **Path:** `GET /config/boost` → `get_scan_state` → `ensure_boost_ledger_tables` + `GET /leveling/boost-rewards` etc.
* **Repro (inspected):**
  - `utils/boost_ledger.py:78,572-582` — `get_scan_state` calls `ensure_boost_ledger_tables(db)` which executes `_MEMBER_LEDGER_SQL` + `_SCAN_STATE_SQL` as `CREATE TABLE IF NOT EXISTS`. Verified no `INSERT/UPDATE/DELETE` of user data on this path.
  - `inspect_dashboard_boost_health` (`boost_ledger.py:1008-1120`) only reads REST and scan state; it never calls `_upsert_scan_state` or any commit.
  - All other dashboard `GET`s checked (`leveling.py:422`, `misc.py:256`, `app.py:1663`) are `SELECT` only.
* **Finding:** **PASS with note.** No `boost_config` / `boost_color_roles` / `leveling_*` row is written on view. The `CREATE TABLE` DDL is technically a write but is idempotent schema-ensurance, not a data mutation, and is the only such case.
* **Root cause if this were considered a violation:** calling `ensure_*` on a `GET` blurs read/write separation and would fire on every page view.
* **Smallest fix (optional hardening, not a vulnerability):** move `ensure_boost_ledger_tables` to app startup / migration (run once at boot, not per-GET). No functional change today; omit if churn is unwanted.
* **Regression test:** `GET /config/boost` on a DB missing `member_boost_scan_state` — assert after `GET`, `boost_config` row count unchanged, but `sqlite_master` now contains the table (expected today) or — after hardening — table already exists from startup and `GET` issues zero DDL.

### 3.5 Unauthenticated / under-privileged write

* **Paths:**
  - `GET /config/boost` unauthenticated
  - `POST /config/boost` unauthenticated / `LEVEL_MODERATOR` without `boost` page access
  - `POST /api/settings/boost` unauthenticated / insufficient level / missing CSRF
* **Repro (inspected):**
  - Page: `permissions.py:require_page("boost")` → `is_session_valid()` false → `redirect(url_for("login"))`; else `_get_permission_level` None or `user_can_access_page` false → `abort(403)`.
  - API: `permissions.py:require_api_permission(LEVEL_ADMIN)` → not `is_session_valid` → `401 {"Not authenticated"}`; no guild → `400`; `LEVEL_RANK < ADMIN` → `403 {"requires ADMIN"}`.
  - CSRF form: `app.py:110 _require_form_csrf` → missing/mismatched `csrf_token` → `403`. CSRF API: `api/__init__.py:63` + `app.py:121` → missing/mismatched `X-CSRF-Token` → `403 {"CSRF validation failed"}`. Both use `secrets.compare_digest`.
* **Finding:** **PASS — blocked before any DB access.** `save_config`/`log_action` are unreachable without passing both auth and CSRF gates. `validate_assignable_role` is never reached for unauth callers.
* **Regression tests (proposed, each expects no DB change):**
  1. `GET /config/boost` with no session → `302` to `/login`.
  2. `POST /config/boost` with no session → `302` or `403`.
  3. `POST /config/boost` with valid session but wrong `csrf_token` → `403`.
  4. `POST /api/settings/boost` with no session → `401`.
  5. `POST /api/settings/boost` as `LEVEL_MODERATOR` → `403`.
  6. `POST /api/settings/boost` with valid session but missing `X-CSRF-Token` → `403`.

### 3.6 Cross-guild write (session is guild A, attacker tries to affect guild B)

Three sub-paths inspected:

**a) Form `POST /config/boost` with forged `guild_id` in body:**
* **Repro:** attacker crafts `guild_id=B` hidden field while session is `A`. `app.py:2058-2074` parses `raw_gid`, validates `form_gid != guild_id` → `render(..., error="Server context mismatch…", conflict_guild_id, active_guild_id), 409`. `save_config`/`log_action` never run. Same check exists for `/config/general` and `/config/welcome`.
* **Finding:** **PASS — 409 with no write.**

**b) API `POST /api/settings/boost` with JSON targeting another guild:**
* **Repro:** payload has no `guild_id` field read (`api/misc.py:190-201` uses only `get_session_guild_id()`). Even if attacker injects `{"guild_id": B, ...}`, it is ignored. Guild is strictly `session["guild_id"]`.
* **Finding:** **PASS — guild is session-bound, not client-controlled.**

**c) Stale-tab header mismatch (`X-Guild-ID`):**
* **Repro:** `dashboard.js:53-70` sends `X-Guild-ID: window.__GUILD_ID__` on every `/api/*` fetch; user switches guild in another tab, old tab's `__GUILD_ID__` is now stale. `app.py:135-145` compares header vs `session["guild_id"]` → `409 {"GUILD_CONTEXT_MISMATCH", expected_guild_id, active_guild_id}`. The JS `ajaxSave` handles `409` explicitly (`dashboard.js:567-581`) — shows toast and preserves dirty state, never retries silently.
* **Finding:** **PASS — 409, preserves user input, no partial write.**
* **GET with `?g=` parameter (context-switch guard):** `permissions.py:102-131` validates `?g=` target: must be single, numeric, `1..2^63-1`, caller must have `user_can_access_page(target, page_name)` else `403`; valid target renders `context_switch.html` interstitial instead of silently mutating `session["guild_id"]`. Verified not a write path.
* **Regression tests:**
  1. Session guild `A`, `POST /config/boost guild_id=B` → `409`, `SELECT * FROM boost_config WHERE guild_id=B` unchanged, `WHERE guild_id=A` unchanged.
  2. Session guild `A`, `POST /api/settings/boost` with `X-Guild-ID: B` → `409 GUILD_CONTEXT_MISMATCH`, no row changed.
  3. Session guild `A`, `GET /config/boost?g=B` as `LEVEL_MODERATOR` without access to `B` → `403`.
  4. `GET /config/boost?g=B` with valid access → `200 context_switch.html`, `session["guild_id"]` still `A`.

---

## 4. Additional checks requested

* **GET that mutates:** none found. Exhaustive scan: every `/api/*` `GET` is `SELECT` only; every dashboard page `GET` is `SELECT` + render. The only `GET`-time `CREATE TABLE` is the `ensure_boost_ledger_tables` noted in §3.4 — not a data mutation and safe to leave, optionally migrate to startup.
* **Role sync / Prestige VI path:** no dashboard route calls `sync_prestige_roles` or `expire_vi_activation`. Those run only in `cogs/boost.py` listeners + `cogs/shop.py` purchase. Dashboard role writes validate via `validate_assignable_role` (checks `managed`, `above_bot`, `dangerous_permissions`, `bot_missing`, `bot_status_unknown` — `role_validation.py:340-400`), so a dashboard write cannot grant an unassignable Prestige or boost role. Added: the `work/prestige-roles` fix (grant-first, preserve on definitive `Forbidden`, report `stale_roles` on removal failure) does not change dashboard behavior — callers ignore the new dict return.
* **Inventory / `reward_engine→equip_engine→inventory→reward_grants→pending_rewards`:** deferred per task — baseline preserved in `work/inventory-delivery`; not exercised by boost dashboard `GET`/`POST`.
* **Duplicates / races on save:** `INSERT … ON CONFLICT(guild_id) DO UPDATE` is idempotent; double-clicking `Save Settings` safely overwrites with same values. `ajaxSave` shows `Saving…` + `setLoading(btn,true)` and handles `409`/`5xx` with retry affordance, but server remains correct even without client debounce.
* **CSRF:** both vectors covered — form token (`base.html:150` → `boost.html:34` → `app.py:110`) and header token (`dashboard.js:39-50` → `api/__init__.py:63` + `app.py:121`). `select-guild` also CSRF-protected (`app.py:474`).

---

## 5. Risk assessment

| Risk | Severity | Status |
|------|----------|--------|
| View writes `boost_config` | Critical | **Not present** — `GET` is read-only |
| Unauthenticated write | Critical | **Blocked** — 401/403/redirect before DB |
| Cross-guild write via form/header/JSON | Critical | **Blocked** — 409 / ignored field |
| Stale-tab overwrite after guild switch | Medium | **Blocked** — `409 GUILD_CONTEXT_MISMATCH` + input preserved |
| Role hierarchy bypass | Medium | **Blocked** — `validate_assignable_role` delta check |
| CSRF bypass | High | **Blocked** — two independent gates |
| `CREATE TABLE` on `GET` | Info | Present but harmless; optional hardening |

---

## 6. Smallest fix (only if hardening is desired)

**Optional — move `ensure_boost_ledger_tables` off the `GET` path.** Today `get_scan_state` ensures tables on every `GET /config/boost`. It is safe, but for strict read/write separation:

1. Call `ensure_boost_ledger_tables` once at app startup (e.g., `dashboard/app.py` after `DB_PATH` init) and in the `boost_ledger_scan_loop` preamble.
2. Remove the `ensure_*` call from `get_scan_state` (or keep it as a no-op fallback behind `CREATE TABLE IF NOT EXISTS`).

No change to `boost_config` logic, permissions, or JS is needed. If this churn is not wanted, **no fix is required** — the current `GET` remains read-only in all meaningful senses.

No other fix is proposed. The page and API already enforce the desired order (validate assignability before mutation), preserve existing valid roles on error, and never mutate on `GET`/refresh/simultaneous view.

---

## 7. Regression tests to add (when a test harness is authorized)

Add to `tests/test_dashboard_boost_security.py` (new file, `pytest` + `app.test_client()`, isolated temp `DB_PATH` and `session` as done in `test_prestige_role_sync_safety`):

* `test_boost_get_does_not_write` — `GET /config/boost` leaves `boost_config` and `audit_log` unchanged.
* `test_boost_refresh_idempotent` — two `GET`s leave row identical.
* `test_boost_concurrent_get_no_write` — `ThreadPool GET×2` no write.
* `test_boost_post_requires_admin` — `LEVEL_MODERATOR` → `403`, no row.
* `test_boost_post_requires_csrf_form` / `…_api` — missing token → `403`.
* `test_boost_post_guild_mismatch_form_409` / `test_boost_api_header_mismatch_409` — `409`, no row touched, other guild untouched.
* `test_boost_get_with_g_param_does_not_switch_session` — `GET /config/boost?g=B` renders switch page, `session.guild_id` unchanged.
* `test_boost_api_guild_id_in_json_is_ignored` — `POST {"guild_id": B, "boost1_role_id": …}` only affects session guild.
* `test_boost_role_validation_delta` — `POST` with role above bot → `400 Invalid … must be above @…`, row unchanged; `POST` with `validate_assignable_role` induced `bot_status_unknown` → `400 Unable to verify…`.
* `test_boost_get_does_not_upsert_scan_cursor` — `GET` leaves `member_boost_scan_state.last_scanned_message_id` unchanged (allow `CREATE TABLE` DDL, assert no row `INSERT`).

All tests are read-only except the final `POST` success case which verifies the single `UPSERT` and `log_action` entry.

---

## 8. What was *not* verified live

Per the read-only constraint, no live HTTP server was started and no `git commit/push/merge` was performed. The conclusions above rest on **line-level inspection of every branch** in the request path plus the shared `verify` harnesses used for Task B (`test_prestige_role_sync_safety_v2` 9/9, `test_prestige_phase2` 19/19). A live `FlaskClient` run would exercise the same code and is expected to reproduce the same 6 `PASS` outcomes; it can be added as the regression suite in §7 without any production change.

---

## 9. References

* `dashboard/app.py:110` `_require_form_csrf`, `:121` `_enforce_csrf_and_guild_context`, `:135` `X-Guild-ID` 409, `:2017` `config_boost` (`GET` vs `POST` branch)
* `dashboard/api/__init__.py:63` `_enforce_csrf`, `:135` guild-context check
* `dashboard/api/misc.py:188` `save_settings_boost` (admin, delta validation, upsert)
* `dashboard/permissions.py:60` `get_session_guild_id`, `:88` `require_page`, `:177` `require_api_permission`
* `dashboard/templates/config/boost.html:34` `csrf_token`, `:83` `saveBoost`, `:125` `ajaxSave('/api/settings/boost')`
* `dashboard/templates/base.html:150` `window.__CSRF_TOKEN__`, `:151` `window.__GUILD_ID__`
* `dashboard/static/js/dashboard.js:32` `patchFetchForCsrf`, `:53` `ajaxSave`, `:567` `409 GUILD_CONTEXT_MISMATCH` handling
* `dashboard/utils/role_validation.py:360` `validate_assignable_role` delta rule, `:280` `compute_role_assignability` hierarchy
* `utils/boost_ledger.py:572` `get_scan_state`, `:1008` `inspect_dashboard_boost_health`
* `cogs/boost.py:131` `_reconcile_prestige`, `cogs/shop.py:109,414` callers (safe with new dict return)

**Next step per task order:** resume Task C Inventory in `work/inventory-delivery` (isolated worktree, smallest correction only, definitive vs ambiguous failure tests) after this audit is accepted. No prod/schema change was made during this audit.
