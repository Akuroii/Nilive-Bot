# Prestige + Boost Dashboard Fix — Verification Report

**Branch** `arena/47beac01-nilive-bot` @ `c2906e8`
**Base** `260a1db` (`origin/main`)
**PR** #150 DRAFT https://github.com/Akuroii/Nilive-Bot/pull/150
**Date** 2026-11-30 UTC

---

## 1. Prestige `sync_prestige_roles` — grant-first + coexistence

**File** `utils/prestige.py:599-780`

Order is now `validate → grant → remove` under `slot_lock(guild.id, member.id)`:

1. Validate `desired_role_id` mapping / existence / hierarchy via `check_bot_role_position`. Missing mapping, deleted role, or role above bot → return `{success: False, preserved: True, stale_roles: []}` without mutating.
2. Grant `desired_role` first via `member.add_roles`. On definitive `4xx/Forbidden/NotFound` and on ambiguous `timeout/5xx/429` (via `is_ambiguous_discord_role_error`) the function preserves outdated roles and returns `success: False`. If `role in member.roles` after exception, treated as success (idempotent retry).
3. Remove outdated **only after** successful grant (or already had desired). Each candidate checked against `role_removal_blocked` and `member.remove_roles`; failures collected in `stale_roles`.
4. `stale_roles` **always** `success: False` (previous code returned `True` when `desired_role is None`). Any stale requires retry — callers see `stale_roles=[...]`.

**Coexistence I–V + VI**

Previously code removed every tier `!= effective`. Now:

```python
permanent_tier = await get_permanent_prestige(guild.id, member.id)
for tier, role_id in role_by_tier.items():
    tier_int = int(tier)
    if 1 <= tier_int <= 5 and tier_int <= permanent_tier: keep
    elif tier_int == effective_tier: keep
    elif tier_int == 6 and effective == 6: keep
    else: remove_if_present
```

- `permanent` comes from `levels.prestige` (0-5). `effective` is `permanent` + booster VI (6) computed by `get_effective_prestige`.
- I–V history coexists: reaching tier 2 keeps tier 1, reaching tier 3 keeps 1+2, etc. Only higher unearned tiers are cleaned.
- VI coexists with permanent I–V when boosted, and is removed when VI expires while permanent stays.

**Ownership policy**

`purchase_prestige` (I–V, Shop) atomically: `BEGIN IMMEDIATE` → validate tier 1-5 + next sequential + `prestige_config.enabled` + `economy.balance >= min_coins` → `UPDATE economy balance=0` → `INSERT ... ON CONFLICT DO UPDATE levels.prestige` → `INSERT purchase_history` → `COMMIT` → `log_transaction` outside tx. No `inventory_items` write, no reward-engine delivery — source of truth is `levels.prestige` + booster state (`utils/prestige.get_effective_prestige`). `activate_booster_prestige` (VI) similarly writes `prestige_vi_activations` + zero-price receipt only. `sync_prestige_roles` is cosmetic (roles), never grants prestige state.

Callers `cogs/shop.py:109,414` and `cogs/boost.py:131` call `sync_prestige_roles` after purchase/booster change and ignore its dict return → safe for existing callers.

### Tests `tests/test_prestige_sync_fix.py` — 13 passed isolated

| # | case | signal |
|---|------|--------|
|01|missing mapping → preserve|PASS|
|02|deleted role id → warning + preserve|PASS|
|03|role above bot → hierarchy warning + preserve|PASS|
|04|definitive add error (Forbidden)|PASS|
|05|ambiguous error (timeout/5xx) + retry idempotent|PASS|
|06|success grant then remove outdated|PASS|
|07|failed removal keeps desired + `stale_roles`|PASS|
|08|idempotent repeat (already has desired)|PASS|
|09|hierarchy corrected then success|PASS|
|10|**I→V coexistence** (tier1 kept when advancing to 2)|PASS|
|11|**desired already present with stale → must fail** (`success False` even though desired present, old buggy `True` path fixed)|PASS|
|12|**VI coexistence** (permanent 2 kept, VI added on boost, VI removed on unboost)|PASS|
|13|return dict safe for callers ignoring it|PASS|

`tests/test_prestige_phase2.py` 19 passed isolated (existing suite) — no regression.

---

## 2. Boost Dashboard — resilient to diagnostics failures

**Files** `dashboard/app.py:2096-2125` (`GET /config/boost`), `dashboard/api/misc.py:247-270` (`POST /api/settings/boost`)

Both routes now:

```python
scan_state_failed = False
try:
    scan_state = run_async(get_scan_state(guild_id))
except Exception as exc:
    logging.getLogger(__name__).warning("get_scan_state failed ...")
    print(f"[BOOST] get_scan_state failed ...")
    scan_state = None
    scan_state_failed = True
try:
    boost_health = inspect_dashboard_boost_health(guild_id, scan_state=scan_state)
    if scan_state_failed and not boost_health.get("warnings"):
        boost_health = {**boost_health, "warnings": ["Health check temporarily unavailable — settings are still saved. Diagnostics will retry."], "status": "unknown"}
except Exception as exc:
    logging.getLogger(__name__).warning("inspect_dashboard_boost_health failed ...")
    print(f"[BOOST] inspect_dashboard_boost_health failed ...")
    boost_health = {"warnings": ["Health check temporarily unavailable — settings are still saved. Diagnostics will retry."], "status": "unknown"}
```

- Diagnostics are best-effort. Fail-closed for data, fail-open for diagnostics — page stays `200`, API save stays `200 {success: true}`.
- Failure is **visible** to admin (template `config/boost.html` renders `boost_health.warnings` in `#boost-ledger-warning`; API returns `warnings` + `boost_health.warnings`), **logged** via `logging.warning` (not just `print`), message is safe/non-sensitive.
- `scan_state` failure now also surfaces warning even when `inspect_dashboard_boost_health` returns empty (e.g. no `DISCORD_TOKEN`), previously silent.

Template `dashboard/templates/config/boost.html:10-24` already renders `boost_health.warnings` — no template change needed.

**Security preserved**

- `@require_page("boost")` / `@require_api_permission(LEVEL_ADMIN)` + `is_session_valid` gate first.
- `GET /config/boost` without session → `302 /login`; `LEVEL_MODERATOR` → `403`; missing guild → `302 /server`.
- `POST /config/boost` CSRF: `_require_form_csrf` compare_digest; guild mismatch `409` with `conflict_guild_id`/`active_guild_id`; API `X-CSRF-Token` + `X-Guild-ID` enforced in `before_request` (`app.py:121`). Verified in tests.

### Tests

**`tests/test_dashboard_boost_security.py` — 11 passed isolated**

- first GET / repeated GET / concurrent GET leave `boost_config`/`audit_log`/`member_boost_scan_state` unchanged (read-only)
- unauth → 302/401/403, moderator → 403, CSRF missing/mismatch → 403, guild mismatch → 409, forged `guild_id` in JSON ignored, no auto `saveBoost` on load, role validation failure leaves DB unchanged

**`tests/test_boost_dashboard_fix.py` — 10 passed isolated**

- admin can open boost + welcome side-by-side 200
- moderator 403, unauth redirect, no-guild 302
- `get_scan_state` raise → 200 + visible “Health check temporarily unavailable”
- `inspect_dashboard_boost_health` raise → 200 + visible warning
- `POST /api/settings/boost` when health raises → 200 `{success:true, warnings:[...]}` (save not failed)
- nav link `href="/config/boost"` + `hx-get` present and not permission-gated in `base.html`
- CSRF + guild checks preserved

---

## 3. Isolated vs combined pytest

- **Isolated** (correct signal): `prestige_sync_fix` 13/13, `dashboard_boost_security` 11/11, `boost_dashboard_fix` 10/10, `prestige_phase2` 19/19.
- **Combined** `pytest tests/test_dashboard_boost_security.py tests/test_boost_dashboard_fix.py tests/test_prestige_sync_fix.py` shows ~10 failures (e.g. `403 != 400`, missing warning) due to **shared global `DATABASE_PATH` / `DB_PATH` harness** — each suite creates its own `tempfile.mkdtemp` and monkey-patches `database.DB_PATH`, `utils.db_config.DB_PATH`, `dashboard.permissions.DB_PATH` at import time. When run in one process, the second suite reuses the first suite’s already-imported modules pointing at the first temp DB, cross-contaminating state. Same combined failure reproduces on baseline `260a1db` (harness limitation, not code regression). Per-suite isolated runs are the reliable signal.

---

## 4. Static audit predecessor

`BOOSTER_DASHBOARD_SECURITY_AUDIT.md` (21K, untracked, not committed) remains the read-only security audit for `/config/boost` & `/api/settings/boost` — verdict: no booster-dashboard vulnerability; `GET` is read-only except idempotent `CREATE TABLE IF NOT EXISTS`; writes require `LEVEL_ADMIN` + CSRF + guild-context `409`. Optional hardening (move `ensure_boost_ledger_tables` to startup) noted info-severity only.

---

## 5. Commit

```
c2906e8 fix(prestige,boost): grant-first prestige sync and resilient boost dashboard
 6 files, 1393 insertions(+), 45 deletions
 dashboard/app.py, dashboard/api/misc.py, utils/prestige.py,
 tests/test_dashboard_boost_security.py (new),
 tests/test_boost_dashboard_fix.py (new),
 tests/test_prestige_sync_fix.py (new)
```

PR #150 Draft — no merge/deploy.

---

## 6. Remaining notes

- No `GET`-time `boost_config` mutation; `CREATE TABLE IF NOT EXISTS` on `GET` is idempotent DDL, optional move to startup not required for correctness.
- Inventory / `reward_engine→equip_engine→inventory→reward_grants→pending_rewards` untouched (preserved in `work/inventory-delivery` worktree per task order).
- `combined` harness should be fixed by per-test `DB_PATH` restoration or subprocess isolation if strict combined CI is needed — out of scope for this surgical fix.
