# Nilive-Bot Role Systems Audit & Booster Level 2 Ledger — Report

## 1. Scope & Branch Lineage
- **Repository**: `Nilive-Bot`
- **Branch**: `fix/role-systems-audit-and-reconciliation`
- **Base Commit (`origin/main`)**: `0409fabd9f099292d0963be2cd3a3780cfc32e43`
- **Prior Audit `HEAD`**: `5345681cdaf8a6797960ea09b1f7cdd41fac0423`
- **`AGENTS.md` / `CLAUDE.md` Parity**: Unmodified (`cmp -s AGENTS.md CLAUDE.md` exit `0`)

This report covers the completed Role Systems Audit & Reconciliation work (`507ce28`..`5345681`) together with **Option 2: Best-Effort Event-Driven Boost Ledger** for Discord Server Booster Level 2 (`boost2_role_id` and `requires_boost_level >= 2` custom boost color roles).

---

## 2. Authorized Additive Database Schema Changes
No existing tables or columns were modified, renamed, or dropped. Exactly three additive SQLite tables exist across this branch (`CREATE TABLE IF NOT EXISTS`):

1. **`role_replacement_reconcile_state`** (`utils/role_replacement.py`, added in `507ce28`):
   - `guild_id INTEGER PRIMARY KEY`, `cursor_user_id INTEGER NOT NULL DEFAULT 0`, `updated_at TEXT NOT NULL`
2. **`member_boost_events`** (`database.py` `init_db()` & `utils/boost_ledger.py`):
   - `guild_id INTEGER NOT NULL`
   - `user_id INTEGER NOT NULL`
   - `message_id INTEGER NOT NULL`
   - `boost_delta INTEGER NOT NULL`
   - `session_premium_since TEXT NOT NULL`
   - `created_at TEXT NOT NULL`
   - `UNIQUE (guild_id, message_id)`
3. **`member_boost_scan_state`** (`database.py` `init_db()` & `utils/boost_ledger.py`):
   - `guild_id INTEGER PRIMARY KEY`
   - `channel_id INTEGER`
   - `last_scanned_message_id INTEGER`
   - `status TEXT NOT NULL DEFAULT 'idle'`
   - `updated_at TEXT NOT NULL`

---

## 3. Option 2: Best-Effort Event-Driven Boost Ledger Architecture

### 3.1 Positive Boost Event Collection & Idempotency (`utils/boost_ledger.py`)
- **Discord System Message Source**: Listens for and scans Discord boost system messages with `MessageType` `8..11` (`premium_guild_subscription`, `premium_guild_tier_1`, `premium_guild_tier_2`, `premium_guild_tier_3`).
- **Member & Delta Extraction**: Identifies the boosting member strictly from `message.author.id` and parses `boost_delta` from `message.content` (`int(content)` when digits `>= 1`, otherwise `1` per Discord's native boost system message format; requires `Intents.message_content`, already enabled in `main.py`).
- **Never Uses Guild Total**: `Guild.premium_subscription_count` (server-wide total including Guild Powerups) is **never** read or used as a per-member boost count.
- **Single Shared Idempotent Entry Point**: Both live `Boost.on_message` events and historical `scan_guild_boost_history()` backfill call `record_boost_system_message(guild, message)`. Duplicate Gateway deliveries, restart replays, and overlapping history scans deduplicate atomically via `INSERT OR IGNORE INTO member_boost_events ... UNIQUE(guild_id, message_id)`.
- **Continuous Session Binding**: Every recorded event is bound to the member's normalized UTC `premium_since` session (`session_premium_since`), and messages predating `premium_since - 120s` (e.g., boost system messages from an older boost streak still sitting in channel history) are rejected so old boost streaks never inflate a new session.

### 3.2 Resumable Bounded History Backfill & Cursor Persistence
- `member_boost_scan_state` persists `(guild_id, channel_id, last_scanned_message_id, status, updated_at)`.
- Startup (`on_ready`), background catch-up (`Boost.boost_ledger_scan_loop`, every 15 minutes, registered in `tests/test_background_task_lifecycle.py`), `/boost_setup`, and `on_guild_update` (when `system_channel_id` or `system_channel_flags` change) run `reconcile_guild_boost_ledger(guild)`.
- History scanning paginates forward (`oldest_first=True`, `after=last_scanned_message_id`, or `after=earliest_active_booster_premium_since - 5m` on initial bootstrap) in bounded batches (`limit=100`, max `5` pages per pass with `0.25s` inter-page pacing) under a per-guild `asyncio.Lock`.
- Handles `discord.HTTPException` (`429` retry-after bounded backoff and graceful pause) and `discord.Forbidden` without blocking the bot event loop or dashboard requests.
- If `guild.system_channel_id` changes, the cursor resets cleanly to scan the newly configured System Messages Channel while `(guild_id, message_id)` uniqueness prevents double counting.

### 3.3 Exact Role Grant, Unknown-History & Ownership Safety Semantics
- **Positive Evidence Required for Level 2**:
  - `boost1_role_id` is granted when `member.premium_since` is present.
  - `boost2_role_id` and `requires_boost_level >= 2` custom `/boostcolor` roles are granted **only** when the member is actively boosting (`premium_since` present) **and** `SUM(boost_delta) >= 2` is recorded in `member_boost_events` for their current `session_premium_since` (or an explicit per-member count wrapper is supplied in unit harnesses).
- **Unavailable / Deleted History (`unknown`, Never Invented)**:
  - If a booster's system message was deleted, predates channel history/permissions, or occurred while boost system messages were disabled, `get_session_boost_count()` returns `(1, False)` (`count_known=False`) and `summarize_guild_boosters_verification()` classifies the member in `unknown_history_user_ids` (surfaced in `/boost_setup` and reconciliation logs). Nero **never** invents a `2` count and **never** strips an already-held role merely because count is unknown.
- **Full Unboost & Departure Cleanup**:
  - When `premium_since` transitions to `None` (full unboost) or a member's departure is confirmed via `_resolve_member` (`discord.NotFound`), `clear_member_boost_session()` clears their session rows and unowned booster roles (`boost1_role_id`, `boost2_role_id`, and custom `/boostcolor` roles) are retired **only** after acquiring `slot_lock(guild_id, user_id)` and verifying `role_removal_blocked(..., retiring="booster")` is `None`.
- **Shared Ownership & Hierarchy Guards Preserved**:
  - `booster_role_entitlements()` in `utils/timed_ownership.py` integrates `get_session_boost_count()` so confirmed `>= 2` ledger boosters are protected against premature removal by expiring Reaction Roles, Shop leases, Equip swaps, or Level role replacements, while Shop permanent inventory, active equipped items, fulfilled Level claims, and non-booster Reaction Roles continue to protect shared roles when a user unboosts.
  - `check_bot_role_position()` remains enforced before role mutations.

### 3.4 Documented Platform Limitations & Dashboard Warnings (`/config/boost`)
1. **No Official Per-Member `2 -> 1` Partial Downgrade Event**:
   - Discord's Bot API exposes no per-member boost count (`GET /guilds/{guild.id}/premium/subscriptions` returns HTTP 403 / code `20001: Bots cannot use this endpoint`) and emits **no** system message or `premium_since` change when a member drops from `2 -> 1` boosts while keeping at least 1 active boost.
   - Accordingly, Nero **does not claim** automatic `2 -> 1` partial downgrade removal and **never** unsafely strips `boost2_role_id` while `premium_since` remains active; `boost2_role_id` is automatically retired on full unboost (`premium_since -> None`, subject to shared ownership) or adjusted manually by server admins.
2. **System Channel & Permission Dependency Warnings**:
   - `inspect_dashboard_boost_health()` (`utils/boost_ledger.py`), wired into `GET /config/boost` (`dashboard/app.py`), `POST /api/settings/boost` (`dashboard/api/misc.py`), and `dashboard/templates/config/boost.html` (`#boost-ledger-warning`), warns admins whenever:
     - No Discord System Messages Channel is configured (`system_channel_id` is `None`);
     - *"Send a message when someone boosts this server"* is disabled (`system_channel_flags & (1 << 1)`);
     - Nero lacks `View Channel` or `Read Message History` in the System Messages Channel; or
     - Persisted `member_boost_scan_state.status` reports degraded collection.
   - False dashboard copy in `dashboard/templates/config/boost.html` claiming automatic `2 -> 1` removal was replaced with accurate documentation of the Boost Ledger and Discord's `2 -> 1` / unknown-history behavior.

---

## 4. Local Test & Regression Verification Summary
*(All tests below are local unit, database, cog, Flask dashboard, and Node.js frontend suites executed in the sandboxed workspace; no live Discord Gateway/production bot credentials or live server roles were touched.)*

### 4.1 New 10-Scenario Boost Ledger Acceptance Suite
- `PYTHONPATH=.:scripts OWNER_ID=999999999 python3 scripts/test_boost_ledger.py -v` -> **Exit `0` (`Ran 10 tests OK`)**:
  1. `test_01_single_boost_grants_level_1_only` — 1 boost grants `boost1_role_id` only, even when `guild.premium_subscription_count == 14`; `/boostcolor` level-2 choices remain locked.
  2. `test_02_two_boosts_in_single_system_message_grants_level_2` — Single system message with `content="2"` (`MessageType.premium_guild_tier_1`) grants both `boost1_role_id` and `boost2_role_id`, fires the 2x announcement, and unlocks `requires_boost_level=2` `/boostcolor`.
  3. `test_03_two_separate_boost_messages_in_same_session_grants_level_2` — Two separate 1-boost messages days apart within the same `premium_since` session accumulate to `2` and grant `boost2_role_id`.
  4. `test_04_duplicate_message_delivery_and_backfill_replay_no_double_count` — Replaying the same live boost message and running history backfill over it keeps `SUM(boost_delta) == 1` and never promotes a 1x booster to Level 2.
  5. `test_05_bot_restart_and_paginated_history_backfill` — Multi-page cursor pagination (`status='bootstrapping'` -> restart -> resume from `last_scanned_message_id` -> `status='ok'`) backfills missed offline boosts and grants `boost2_role_id` only to confirmed 2x boosters.
  6. `test_06_deleted_or_unavailable_system_message_marks_unknown_not_invented` — Active booster with deleted/missing system message gets `boost1_role_id`, `0` ledger rows, `(1, False)` effective level, and is listed in `unknown_history_user_ids` without inventing Level 2.
  7. `test_07_new_boost_session_clears_and_ignores_prior_session_events` — Full unboost clears ledger rows, and a subsequent 1x boost session ignores older `content="2"` system messages still present in channel history (including across `on_guild_update` system-channel rescan).
  8. `test_08_missing_system_channel_and_permission_warnings_bot_and_dashboard` — Missing `View Channel` and missing `system_channel` produce explicit bot reconciliation warnings, `#boost-ledger-warning` banner on `GET /config/boost`, and `warnings` array on `POST /api/settings/boost`.
  9. `test_09_partial_downgrade_limitation_no_unsafe_removal` — During an active `premium_since` session (both confirmed 2x ledger boosters and manual/pre-existing unverified `boost2_role_id` holders), neither `on_member_update` nor competing timed Reaction Role expiry strips `boost2_role_id`.
  10. `test_10_shared_ownership_and_hierarchy_guards_preserved` — `check_bot_role_position` blocks assigning roles above Nero's top role, and full unboost removes unowned `boost1_role_id` while preserving `boost2_role_id` owned via permanent Shop `inventory_items`.

### 4.2 Full Regression Matrix Executed
- **30 Python verification & regression suites**: `30/30` passed (all exit `0`), covering Booster (`test_boost_ledger.py`, `test_boost_event_path.py`, `test_boost_member_level.py`, `test_booster_rewards.py`), Role Systems Hardening (`test_role_systems_hardening.py`), Background Loop Lifecycle (`test_background_task_lifecycle.py`, `36/36` across all `20` loops), Role Replacement (`test_role_replacement.py`, `test_role_replacement_dashboard.py`), Select/Studio Reaction Roles (`test_select_roles_acceptance.py`, `test_studio_acceptance.py`), Leveling & Claims (`test_f01_f03_role_reconciliation_and_purchase.py`, `test_f02_level_claim_conflicts.py`, `test_rejoin_reconciliation.py`, `test_level_reward_role_progression.py`, `test_reward_name_conflicts.py`, `test_xp_safety_audit.py`), Prestige & Prestige VI (`test_prestige_api.py`, `test_vi_lifecycle.py`, `test_vi_shop_api.py`), Shop & Ownership (`test_role_linked_shop_items.py`, `test_shop_product_management.py`, `test_free_shop_items.py`, `test_blacklist_shared_roles.py`, `test_blacklist_bot_sweep.py`, `test_member_blacklist_d3.py`), and Dashboard (`test_dashboard_stabilization_audit.py`, `test_workstream2_roles_acceptance.py`, `test_workstream3_tables_acceptance.py`, `test_minigame_api.py`, `test_missions_v2.py`).
- **33 Node.js frontend suites**: `33/33` passed (all exit `0`).
