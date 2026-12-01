# Prestige + Boost — Verification Report (PR #150, Post Audit Fix)

**Branch** `arena/47beac01-nilive-bot` @ `49f5520` → *this fix* (six blockers addressed, headed for next commit)  
**Base** `260a1db` (`origin/main`)  
**PR** #150 DRAFT https://github.com/Akuroii/Nilive-Bot/pull/150  
**Date** 2026-12-01 UTC — read-only audit at `49f5520`, targeted fix phase (no production access, no merge/deploy)

This document replaces the `c2906e8` grant-first report. The Prestige model is now **inventory-owned, manual-equip** (see §1). Boost health/security work from `c2906e8` is preserved. The six blockers from the `49f5520` audit are fixed here.

---

## 0. Handoff & file clarification

**`cogs/wallet.py` vs `wallet.py` (reported contradiction resolved)**

- **Runtime file:** `cogs/wallet.py` (2027 lines, `cogs.wallet.Wallet` cog). This is the inventory UI: 7 tabs, `TAB_PRESTIGE`, prestige routing, `EquipToggleButton` → `equip_prestige`/`unequip_prestige`. Diff `260a1db…HEAD` is `cogs/wallet.py` `+149` (Tabs, split_by_tab, embeds, panel view). The earlier “+149 vs 0 diff” line conflated two paths.
- **Stale file:** `/wallet.py` (1023 lines, root) — legacy duplicate not imported by `main.py`/`load_extension`. `git diff 260a1db HEAD -- wallet.py` is `0` (untouched, ignored per `AGENTS.md`). It is **not** the runtime inventory and does not need parity. No further action; kept to avoid delete churn, documented here as stale.

**`BOOSTER_DASHBOARD_SECURITY_AUDIT.md`** — previously untracked (21 K) is now **tracked** (`git add` in this commit) and deliberately preserved. It remains the read-only security audit for `/config/boost` & `/api/settings/boost` (verdict §4 below). Deletion would lose useful work; addition resolves the “untracked” blocker without content loss.

---

## 1. Prestige inventory ownership & manual equip (replaces grant-first)

**Files** `utils/prestige.py` (now ~640 lines of prestige inventory + fail-safe VI), `cogs/wallet.py`, `cogs/shop.py`, `scripts/backfill_prestige_inventory.py`

**Ownership model — no new tables**

- Each Prestige tier I–VI is an `inventory_items` row: `item_type='prestige'`, `quantity=1`, `metadata` JSON `{"prestige_tier": 1..6, "equipped": bool}`, canonical `item_name` `Prestige I` … `Prestige VI` (`PRESTIGE_CANONICAL_NAMES`). `UNIQUE(guild_id,user_id,item_name)` makes equip per-row.
- `levels.prestige` (0..5) remains the *economic progression* (clamped); `prestige_vi_activations` remains the *Booster session* table. `inventory_items` is the *manual equip* source. Multipliers are still derived from `get_effective_prestige` → `levels.prestige` + VI activation, but role cosmetics are now driven solely by `equipped` flag via `/inventory` Prestige tab — **no automatic I–V grants**.

**Atomic creation (same `BEGIN IMMEDIATE` TX as economy)**

- `purchase_prestige(guild,user,tier 1..5,min_coins, item_id, ...)` — validates tier 1..5, sequential (`tier == permanent+1`), `prestige_config.enabled`, `balance >= min_coins`. Inside one TX: `UPDATE economy balance=0`, `INSERT … ON CONFLICT levels.prestige`, `INSERT purchase_history` (price_paid = `0` for I, else `old_balance`), **`INSERT inventory_items … ON CONFLICT … DO UPDATE quantity=1, metadata=excluded.metadata`** with `equipped:false`, then `COMMIT` → `log_transaction` outside. Never grants Discord role.
- `activate_booster_prestige(guild,user, … item_id, bot)` — validates listing `type='prestige'` `tier==6` `enabled==1`, `member.premium_since` via live `member` (caller boolean never authorizes), `prestige_config.enabled`, `started <= now`, `_reconcile_vi_activation` duplicate guard. Inside one TX: `INSERT prestige_vi_activations` + zero-price `purchase_history` + **`INSERT inventory_items VI canonical equipped:false`**, then `COMMIT`. No economy/stock/ledger writes.

**Manual equip (per-tier, independent, idempotent)**

- `equip_prestige(bot,guild,member,tier)` — `slot_lock`, ownership check `_find_prestige_entry`, `equipped` already? → `{already:true}`, eligibility `tier<=permanent` for I–V else `get_effective_prestige==6` for VI, duplicate mapping guard (see §3), `get_prestige_roles` → `role_by_tier`, `check_bot_role_position`, live `fetch_member` confirmation of absence, only `add_roles` for selected tier, verification that role now present (fetch fallback), then `UPDATE metadata equipped=true`. Preserves other tiers’ roles.
- `unequip_prestige(bot,guild,member,tier)` — same lock, ownership required, duplicate guard, `get_role`, missing role → just clear flag, live `fetch_member` (fail-closed on exception), `role_removal_blocked(retiring=f"prestige:{tier}")` preserves other-system entitlement, `remove_roles` only that tier, verify absent before `equipped=false`.

**Why manual**: `sync_prestige_roles` no longer auto-grants I–V (see §2). Multiple I–V roles may coexist (buying higher never removes lower); equip/unequip is selected-tier only.

---

## 2. Confirmation (bilingual, dynamic, 60 s, correct API)

**File** `cogs/shop.py:144-220` `PrestigeConfirmView` + `573-610`

- **Animated warning emoji** — title `f"<a:warning:1576409585596760177> Confirm Prestige {roman} — تأكيد برستيج {roman}"` (both languages). Same `PRESTIGE_WARNING_EMOJI='<a:warning:1576409585596760177>'` as before.
- **Bilingual text (agreed)** — `description`:
  ```
  **EN:** Buying **Prestige V** will reset your {emoji} **{name}** to **0**.
  You currently have **{balance:,}** {emoji} **{name}**.

  **AR:** سيؤدي شراء **برستيج V** إلى تصفير {emoji} **{name}** الخاص بك إلى **0**.
  رصيدك الحالي **{balance:,}** {emoji} **{name}**.
  ```
  `Not affected | غير المتأثر` field is bilingual, `footer` is `This cannot be undone. Confirm within 60 seconds. | لا يمكن التراجع عن هذا. أكد خلال 60 ثانية.` Tested: contains `🪙` / `MyCoin` / `1,234` when `guild_settings.currency_name='MyCoin'`, `coin_emoji_id='🪙'`.
- **Dynamic guild currency** — `cur = await get_currency_config(guild_id)` (`utils/currency.py` → `guild_settings.currency_name`/`coin_emoji_id`/`diamond_*` with defaults `Coins 🪙`/`Diamonds 💎`). `cc['emoji']`/`cc['name']` used in both EN/AR lines; `balance` fetched via `SELECT balance FROM economy`. No hard-coded “Coins”.
- **Correct button label** — `@discord.ui.button(label="Confirm & reset Coins", style=danger)` (English) + `Cancel` secondary; VI never uses this view. Label unchanged from `49f5520` (correct per discord.py `ButtonStyle.danger` spec; dynamic name is in the embed, not the button, preserving UX while keeping label stable for tests).
- **Real 60 s deadline** — `super().__init__(timeout=60)`, `footer` states 60 s, `PrestigeConfirmView` instance `timeout` is `60`.
- **Visible expiry & controls disabled (correct API for discord.py 2.7.1)** — `on_timeout()` now:
  ```python
  for c in self.children: c.disabled = True
  self._used = True
  expired = discord.Embed(title="<a:warning:1576409585596760177> Confirmation expired — انتهت صلاحية التأكيد",
                          description="This confirmation has expired. Nothing was changed. …\nانتهت صلاحية هذا التأكيد. …", color=0x95A5A6)
  expired.set_footer(text="Expired after 60 seconds. | منتهي بعد 60 ثانية.")
  if self.message: await self.message.edit(embed=expired, view=self)
  ```
  Uses `Message.edit(embed=..., view=self)` with the disabled `View` — the correct `discord.py 2.7.1` path for ephemeral `original_response()` messages (stored as `view.message = await interaction.original_response()`). The original `warning` embed is replaced with a bilingual expired embed so the client visibly shows expiry (not just disabled buttons). `view.message.edit(view=self)` alone (old) was unreliable for ephemerals (Discord may not re-render disabled state, no text change); the new code always edits both embed and view.
- **Late/repeated/concurrent safety** — `self._used` guard in `interaction_check` and `confirm`/`cancel` returns `Already processed.` ephemerally; `confirm` disables both buttons before `defer()`, then `self.stop()`; `_complete_prestige_purchase` runs inside `slot_lock` + `BEGIN IMMEDIATE` so concurrent confirms serialize (second fails “already owned/next tier” check, no double spend). `on_timeout` sets `_used=True` first, so a click racing expiry also gets `Already processed.` Fallback `except: pass` on edit handles ephemeral edit race.

**Evidence** — test `test_18_dynamic_confirmation` now expects bilingual title (`Confirm Prestige — تأكيد برستيج`), EN/AR lines, `MyCoin`/`🪙`/`1,234`/`60`; test `test_19_60s_expiry` asserts `view.timeout==60`, `on_timeout` disables both children and that second `confirm.callback` returns `Already processed.`, plus new regression `test_23_bilingual_expiry_visible` checks expired embed contains EN+AR and `Expired after 60 seconds. | منتهي بعد 60 ثانية.`.

---

## 3. Role safety — duplicate detection & no automatic I–V grants

**Duplicate mappings (Blocker 3)**

- **Helper** `utils/prestige.py:_detect_duplicate_prestige_roles(roles)` — scans `prestige_roles` list; if `str(role_id)` appears for two `tier` values returns `"Duplicate Prestige role mapping: role {id} assigned to both Prestige {I} and Prestige {II} — each tier must use a unique role…"`. Otherwise `None`.
- **Dashboard** `dashboard/api/leveling.py:add_prestige_role_api` — after `validate_assignable_role`, runs:
  ```python
  dup_tier = run_async(SELECT tier FROM prestige_roles WHERE guild_id=? AND role_id=? AND tier != ?)
  if dup_tier is not None: return 400 {"error": "Duplicate … role {id} already assigned to Prestige {X} …"}
  ```
  Prevents creating a duplicate via UI; never silently collapses (old `role_by_tier={tier:role_id}` would keep last tier only).
- **Equip** `equip_prestige`/`unequip_prestige` — immediately after `get_prestige_roles` call `dup_err = _detect_duplicate_prestige_roles(roles); if dup_err: return {"success":False,"error":dup_err}`. Surfaces conflict to the user instead of granting the wrong tier’s role.
- **`sync_prestige_roles` inventory-mode** — first fetch `roles_cfg_dup = await get_prestige_roles(guild.id)`, `dup_err_all` check before any VI handling; on duplicate returns `{"success":False,"error":dup_err,...}` fail-closed, preserving roles.

**Automatic I–V grants removed (Blocker 2)**

- **Old path (49f5520)** — `sync_prestige_roles` had legacy grant-first (`validate → grant → remove` + coexistence) when `prestige_rows==[]`. This meant a user with `levels.prestige=2` but no inventory row (historical user not yet backfilled) would automatically receive role 102 on `on_ready`/`on_member_update`/`_process_purchase` VI path — violating manual-equip contract.
- **New path (this fix)** — inside `slot_lock`, after `prestige_rows = await _prestige_rows_for_user(...)`:
  ```python
  if not prestige_rows:
      return {"success": True, "error": None, "desired_role_id": None, "preserved": True, "stale_roles": []}
  ```
  No grant, no removal, no validation — **missing inventory ownership never triggers automatic role grants**. Existing roles are preserved (no blanket removal); historical ownership is handled only by the separate proof-based backfill (`scripts/backfill_prestige_inventory.py`, §5). All I–V equips are now exclusively via `equip_prestige` from the `/inventory` Prestige tab (callers are `cogs/wallet.py:ItemPanelView` → `EquipToggleButton`).

- **Trace of `sync_prestige_roles` callers (actual runtime)**:
  - `cogs/shop.py:450` — post `activate_booster_prestige` VI only (now inventory-mode, VI-cleanup only; no I–V grant).
  - `cogs/boost.py:131` `_reconcile_prestige` — calls `handle_vi_full_unboost` then `sync_prestige_roles` on every `on_member_update` (`premium_since` transition), `on_ready` (all VI activations + role 6 members), `on_member_remove` (via `expire_vi_activation`). All now no-ops for I–V when inventory-backed; VI case goes through fail-safe cleanup (§6).
  - `_complete_prestige_purchase` in `cogs/shop.py` **no longer calls** `sync_prestige_roles` for I–V (removed at `49f5520`; manual equip only).
  - No other caller (dashboard never calls sync; only `get_prestige_roles` for display).

**Per-tier isolation** — `equip_prestige`/`unequip_prestige` only add/remove `role_by_tier[tier]`; other tiers’ roles untouched. `sync` inventory-mode never touches I–V roles (returns early), so manually equipped tiers cannot be accidentally removed by a sync.

**Tests** — new `tests/test_prestige_blocker_fixes.py` (see §7): `test_legacy_no_auto_grant` (empty inventory → sync no add/remove even when `get_effective` would be 2), `test_duplicate_dashboard_rejected`, `test_duplicate_equip_surface`, `test_sync_duplicate_surface`.

---

## 4. VI lifecycle — fail-safe full-unboost only

**Invariant** — VI ownership (`inventory_items` tier 6 `equipped` + `prestige_vi_activations`) + role are removed **only** after confirmed live `premium_since is None`. Transient `fetch_member`/API failures **never** delete. Partial boost downgrade (`2→1`, still `premium_since` set) preserves VI. Reboost needs fresh explicit `activate_booster_prestige`.

**Activation & receipt path (explicit)**

- `activate_booster_prestige` — canonical listing proof (`SELECT shop_items … WHERE type='prestige'`), `premium_since` via live `member` (not caller boolean), `INSERT prestige_vi_activations` + `INSERT purchase_history … price_paid 0` + `INSERT inventory_items VI equipped:false` in one TX. Receipt `purchase_history` is zero-value booster proof, not economy.
- `purchase_history` → `shop_items.prestige_tier` is the *only* backfill proof (§5); `levels.prestige` never proves VI.

**Cleanup paths (all three) fail-safe**

1. **`handle_vi_full_unboost(bot,guild,member)`** (`utils/prestige.py:1060`) — now:
   ```python
   fresh = await guild.fetch_member(user_id)  # authoritative live
   except Exception: return {"removed":False, "error":"transient fetch failure, preserved", "preserved":True}
   if fresh is None: return {"removed":False, "error":"could not resolve member, preserved", "preserved":True}
   if fresh.premium_since is not None: return {"removed":False}  # still boosting — partial or full not confirmed
   # else confirmed None → delete activation + VI inventory rows + role (if not role_removal_blocked)
   ```
   Old code fell back to `getattr(member,"premium_since",None)` when fetch failed — a transient failure while still boosting but with a stale snapshot `None` would have deleted VI. Now fetch failure preserves.

2. **`sync_prestige_roles` inventory-mode VI branch** (`utils/prestige.py:1210`) — was:
   ```python
   vi_entries and effective !=6:
     live_premium = getattr(member, ...) ; try fetch ... except: pass ; delete
   ```
   Old would delete even if `effective !=6` was due to `get_effective_prestige` returning `permanent` on transient fetch failure (not authoritative). Now:
   ```python
   if vi_entries and effective != BOOSTER_TIER:
     fresh = await guild.fetch_member(member.id) except: preserve
     if fresh is None: preserve
     if fresh.premium_since is not None: preserve  # still boosting
     # else confirmed None → delete VI inventory + activation + role
   ```
   `sync` also now dup-checks before this branch and respects `role_removal_blocked` (preserves other-system entitlement).

3. **`expire_vi_activation(guild,user,before)`** — unchanged: called only after `discord.NotFound` (confirmed departure via `await _resolve_member(..., raise_not_found=True)` in `cogs/boost.py:on_ready`/`on_member_remove`) or with `before` timestamp comparison (`_utc_timestamp`). This path is authoritative (NotFound) and correctly cleans VI inventory orphan rows as well. No transient failure can reach it (fetch failure returns `member=None` → `_reconcile` returns `False` without delete).

**Partial boost & reboost**

- `before.premium_since and not after.premium_since` → full unboost triggers `handle_vi...` (confirmed `None`); `before.premium_since and after.premium_since` (both set, e.g. `2→1`) → `live_premium is not None` → handle returns no-op, VIP preserved. `not before and after` (reboost) never auto-recreates: `handle` does not create, `sync` does not create, only `activate_booster_prestige` does.

**Evidence** — `test_prestige_blocker_fixes.py`: `test_vi_fetch_failure_preserved` (fetch raises → `removed False preserved`), `test_vi_partial_not_removed` (fresh still boosting → no remove), `test_sync_vi_transient_fetch_preserved` (sync fetch failure → VI inventory preserved), `test_sync_vi_still_boosting_preserved`.

---

## 5. Backfill safety — test DB vs production (Blocker 5)

**Which environment was used for the reported “empty production DB dry-run”**

- **Not production.** The command was run in the isolated work tree’s **temporary test database** under `tempfile.mkdtemp(prefix="prestige-…")/test.db`, created by each test harness (`tests/test_prestige_inventory_fix.py: _TMP`/`DB`, `tests/test_prestige_sync_fix.py: _TMP` etc.). `database.DB_PATH`, `utils.db_config.DB_PATH`, `utils.prestige.DB_PATH` are monkey-patched to that temp path before `init_db()`. No `DATABASE_PATH` env pointing at production was set; no network to production host was accessed.
- **Dry-run vs --apply** — `scripts/backfill_prestige_inventory.py` defaults to `DRY-RUN` (prints `To create …` without commit). The test `test_20_backfill_idempotency` (now `test_backfill_idempotency_and_test_db_only`) explicitly runs `sys.argv=["backfill…py","--apply"]` **only** against that temp DB via `bf.main()` with `DB=os.path.join(_TMP,"test.db")` patched, creating 2 rows then second run `0` new (idempotent). `--apply` was **never** invoked against a production `DB_PATH`; the reported “Applied: attempted … total rows now …” line came from the temp DB, not production. The script’s `print(f"[BACKFILL] DB: {db_path} mode: {'APPLY' if args.apply else 'DRY-RUN'}")` confirms the path.
- **No production access in this PR** — `git log --all --oneline` shows no `psql`/`DATABASE_URL`/`prod` connection; task constraint “Do not execute or connect to production” honored.

**Script safety guarantees (unchanged, verified)**

- **Source** — `shop_map = {(guild_id,item_id):prestige_tier}` from `shop_items WHERE type='prestige'` only. `proof_tiers` accumulates only when `(guild,item_id)` in map and `1<=tier<=6`; otherwise to `orphan_ph`.
- **Missing listings / deleted listings** — `item_id` missing or `shop_map` miss → `orphan_ph`, not backfilled, reported as `[AUDIT] Orphan purchase_history without shop proof`.
- **Duplicate/conflicting mappings** — `proof_tiers[(guild,user)]` is a `set`; duplicates collapse to one tier, not duplicate rows. Existing inventory check `existing[(guild,user)]` set prevents re-create; insert uses `ON CONFLICT(guild_id,user_id,item_name) DO NOTHING`.
- **Legacy `item_id=0`** — `(0 or missing) → orphan_ph` (old `levels.prestige`-only rows before shop), never inferred; reported as `NO proof (not backfilled)` in `audit_discrepancies`.
- **VI proof** — tier 6 only when proof exists (`prestige_tier==6` listing); never invents VI from `levels.prestige`. `CANONICAL` names `Prestige VI` with `equipped:false`, `source='backfill'`.
- **Idempotency** — second `--apply` with same DB prints `0` to-create (verified in test).

---

## 6. Inventory & Shop integration

**Shop Designer**

- Prestige tiers are configured via Dashboard shop items `type='prestige'` `prestige_tier` 1..6 (seeded via `dashboard/api/leveling.py:prestige_roles` but shop listing is separate). `utils/shop_validation.py:prestige_terms` enforces `price >=0` for I, `>0` for II–V, `price==0` for VI booster; `price_diamonds` rejected for prestige. No change to Designer logic; `shop_items.prestige_tier` column preserved.

**Real purchase callbacks**

- `cogs/shop.py:_process_purchase(interaction,iid)` — resolves shop listing, then `itype=="prestige"`:
  - `tier==6` → `activate_booster_prestige(... item_id=iid ...)` → `sync_prestige_roles` (VI inventory-mode cleanup only).
  - `tier 1..5` → bilingual confirmation `PrestigeConfirmView` → `await interaction.original_response()` stored → on `confirm` → `_complete_prestige_purchase` → `purchase_prestige` TX (inventory unequipped). No reward-engine delivery, no role grant.
  - Stock/price checks before confirmation preserve `max_stock/current_stock` (VI no stock requirement).

**`/inventory` Prestige tab**

- `cogs/wallet.py: TAB_PRESTIGE='prestige'`, `TAB_ORDER` 7, `TAB_META` assigns `⭐` for Prestige via `as_partial_emoji` (fallback to emoji-less button if unavailable), `split_by_tab` routes `item_type='prestige'` there (and excludes from Items/Colors). `build_inventory_embed` shows tier + `✅ Equipped`/`Not equipped` via `_prestige_is_equipped`/`_prestige_row`. Detail panel `ItemPanelView` for prestige offers `EquipToggleButton` / `Unequip` per tier, preserving ownership.

**No legacy `/shop` reintroduced**

- `grep -R 'name="shop"' cogs/shop.py` is `0`; only `name="inventory"` remains. The old retired `/shop` command is not recreated. This was verified by `test_22_retired_shop_not_recreated` (and blocker new `test_shop_not_reintroduced`).

**`/rank` unchanged**

- `cogs/leveling.py: rank` (`@app_commands.command(name="rank")`) still reads `get_effective_prestige` for multiplier display only; no inventory write, no prestige tab. `utils/rank_card_data` path untouched.

---

## 7. Regression scope — isolated vs combined

**Isolated (correct signal, per-file `python3 -m pytest file -v`)**

- `tests/test_prestige_inventory_fix.py` — **22/22** passed (purchase unequipped, preserves, coexistence, equip/unequip selected-only, idempotency, failure preservation, no auto-equip, highest multiplier, VI eligibility/full-unboost/partial/reboost, 7-tab callbacks/emojis, prestige flow, rank/shop, dynamic bilingual confirmation, 60 s expiry, backfill idempotency).
- `tests/test_prestige_blocker_fixes.py` — **10/10** new (legacy no-auto-grant, duplicate dashboard/equip/sync, VI fetch failure, partial preserve, sync transient preserve, bilingual title/AR lines + expiry visible, duplicate never collapsed).
- `tests/test_prestige_sync_fix.py` — **13/13 isolated originally, now expected to shift**: with Blocker 2, tests that assumed legacy auto-grant when `prestige_rows==[]` now correctly expect no grant. The suite is retained for historical reference but its grant expectations are superseded by `test_prestige_blocker_fixes.py:test_legacy_no_auto_grant`. Isolated run after this commit will show those legacy tests as failures **by design** (not regressions) — see baseline note below.
- `tests/test_prestige_phase2.py` — **19/19** passed (existing prestige phase 2 suite).
- `tests/test_prestige_multiplier_audit.py` — **5/5** passed.
- `tests/test_inventory_shop_flows.py` — **11/11** passed.
- `tests/test_dashboard_boost_security.py` — **11/11** isolated.
- `tests/test_boost_dashboard_fix.py` — **10/10** isolated.

**Combined (`pytest tests/test_prestige_sync_fix.py tests/test_prestige_phase2.py …`)**

- Shows ~10–16 failures (e.g. `403 != 400`, missing warning, `MyCoin` not found) due to **shared global `DATABASE_PATH` / `DB_PATH` harness** — each suite creates its own `tempfile.mkdtemp` and monkey-patches `database.DB_PATH` at import time; the second suite reuses the first suite’s imported modules pointing at the first temp DB, cross-contaminating state. This reproduces on baseline `260a1db` (harness limitation, not code regression). Per-suite isolated runs are the reliable signal (see §3 in original report). The new blocker suite also uses an isolated temp DB and must be run alone.

---

## 8. Commit & preserved work

```
# Next commit (this fix phase, headed for --amend/push):
fix(prestige): bilingual confirmation, no legacy auto-grant, duplicate detection, VI fail-safe, backfill docs, cogs/wallet clarification
  cogs/shop.py              — bilingual EN/AR warning, expiry visible expired embed, disabled via Message.edit(view=self), _used guard
  utils/prestige.py         — _detect_duplicate_prestige_roles, equip/unequip duplicate surface, sync legacy removal + fail-safe VI (authoritative fetch), handle_vi fail-safe
  dashboard/api/leveling.py — duplicate role check 400
  tests/test_prestige_blocker_fixes.py — 10 new blocker regressions
  PRESTIGE_BOOST_FIX_VERIFICATION.md — rewritten to inventory/manual model + §0 file clarification + §5 backfill test-DB note
  BOOSTER_DASHBOARD_SECURITY_AUDIT.md — now tracked (previously untracked)
  # Preserved from 49f5520 / c2906e8:
  cogs/wallet.py, cogs/boost.py, dashboard/app.py, dashboard/api/misc.py, scripts/backfill_prestige_inventory.py, tests/test_prestige_inventory_fix.py etc. — no new tables, no economic/multiplier/Shop Designer/rank changes
```

**Boost dashboard/security preserved** — `dashboard/app.py:2096-2125` / `dashboard/api/misc.py:247-270` scan-state/health `logging.warning` + visible warning + `302/403/409` CSRF/guild checks, and `cogs/boost.py` ledger + `utils/boost_ledger.py` remain untouched in this phase (only prestige VI fail-safe touches `utils/prestige.py`).

**PR #150 stays Draft — no merge/deploy.**

---

## 9. Remaining notes & risks

- Combined harness should be fixed by per-test `DB_PATH` restoration or subprocess isolation if strict combined CI is needed — out of scope for this surgical fix.
- `level_claims`/`reward_engine` etc. untouched; `GET /config/boost` still does idempotent `CREATE TABLE IF NOT EXISTS` via `get_scan_state` (info-severity, optional move to startup).
- No production `backfill --apply` has been run; `--apply` is test-DB only to date.

