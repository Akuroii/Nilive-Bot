# Nilive-Bot — Interim Changes Package (Pre-Launch Review, in progress)

This is a **partial, interim** deliverable: only the fixes completed and
verified so far in the pre-launch review. It does **not** cover the full
original brief (inventory emoji resilience, Prestige confirmation copy,
Inventory Designer avatar preview, #151 reconciliation, broader launch
audit, independent review, final packaging) — those are still in progress
and are intentionally left out of this package. Nothing here is a
placeholder or unfinished stub; everything included is complete and tested.

## Base revision

```
d9f2046144a8024255908d46d1488d82d5001015
```
This is current `main`'s HEAD at the time this package was prepared
(it already includes merged PR #150). Verify before applying:

```bash
git rev-parse HEAD   # expect d9f2046144a8024255908d46d1488d82d5001015
```

## How to apply

Everything in this package sits at its exact project-relative path
(`scripts/...`, `utils/...`). From your working copy, checked out at the
base revision above:

```bash
unzip Nilive-Bot_InterimChanges.zip -d /tmp/nilive_changes
cp -r /tmp/nilive_changes/scripts/. ./scripts/
cp -r /tmp/nilive_changes/utils/.   ./utils/
```

This **overwrites** the 5 modified files below with their complete new
content (not a diff/patch — full file replacements) and **adds** the 3 new
test files. No deletions, no schema/DB changes, no dependency changes.

## Files changed (5)

| File | What changed |
|---|---|
| `utils/prestige.py` | **N2** fix: `activate_booster_prestige` now requires an authoritative, just-fetched Discord member (fetched *before* the SQLite write transaction opens) to verify current Booster status, instead of trusting `guild.get_member()` cache with a fetch-on-miss fallback. Fails closed (no activation) on any fetch failure. **N1** fix: added `vi_status_uncertain()` — a small helper the retention/entitlement path uses to tell "confirmed not entitled" apart from "can't be determined right now," so uncertainty is never silently treated as proof of non-entitlement. |
| `utils/timed_ownership.py` | **N1** fix: `prestige_role_entitled_ids()` now calls `vi_status_uncertain()` and raises the already-existing `EntitlementCheckError` (which every caller already handles as "keep, don't remove") when a VI activation exists but current boost status can't be read — instead of silently reporting "not entitled," which previously let `reconcile_role_retentions()` remove the Discord role and clear the retention record on nothing more than an unreadable member snapshot. |
| `utils/trade_engine.py` | **M1** fix: `_trade_item_conflict()` previously had *no* check at all for Prestige-typed inventory records — only `temp_role` was blocked, so a Prestige tier or Prestige VI item could be traded away freely. Added a block for `item_type == "prestige"`, plus (defense-in-depth) a metadata-based check (`_is_prestige_record()`) that also catches a Prestige record ever mis-stored under `item_type` of `"item"`/`"custom"` but with a `prestige_tier` in its metadata. |
| `utils/permissions.py` | `@Void`-style warning fix: `check_bot_role_position()` reported every Discord-managed role as "managed by an integration," which sends people chasing a nonexistent third-party bot when the role is often Discord's own Server Booster role. Added `_managed_role_reason()`, which reads the role's actual `discord.py` `RoleTags` (Booster / bot / integration / linked role / subscription) and names the real category. Never guesses an owner it can't see in the tags; falls back to the old generic wording if tags are unreadable. |
| `scripts/phase1_support.py` | Test-infra only: the shared fake-bot/guild fixture (`bot_for()`) had no `fetch_member`, only `get_member`, so it couldn't exercise code that correctly forces a live fetch (the N2 fix above, and others already on main). Added an `AsyncMock` default that returns the same member — purely additive, doesn't change behavior for any test not using it. |

## Files added (3) — all new regression tests

- `scripts/test_prestige_trade_block.py` — M1: blocks a literal `item_type="prestige"` record; blocks a metadata-identified record mis-typed as `"item"`/`"custom"`; and exercises the fix through both real UI entry points (`ItemPickerSelect`→`ItemQuantityModal` and the manual `AddItemModal` fallback), not just a direct call to the checker.
- `scripts/test_managed_role_diagnostics.py` — the `@Void` fix: Booster role, bot role, integration role each get their specific message; unreadable tags fall back safely.
- `scripts/test_vi_retention_chain.py` — N1: runs the real `reconcile_role_retentions()` chain end-to-end for a genuinely-entitled member (preserved), an unresolvable member (untouched), uncertain boost-status evidence (activation *and* role *and* obligation all preserved — this is the scenario that was broken before the fix), and a confirmed-expired session (correctly cleaned up, to prove the fix didn't disable legitimate expiry).

## Test results

All run directly against this exact code, this session:

| Suite | Result |
|---|---|
| `scripts/test_prestige_trade_block.py` (new) | 5/5 passed |
| `scripts/test_managed_role_diagnostics.py` (new) | 4/4 passed |
| `scripts/test_vi_retention_chain.py` (new) | 4/4 passed |
| `scripts/test_vi_lifecycle.py` | 35/38 passed — 3 failures are **pre-existing on unmodified main**, confirmed by running the unmodified file; unrelated to this changeset (a stale assertion list in a helper that predates a later VI-inventory-row feature) |
| `scripts/test_prestige_one_free.py` | 13/13 passed (32 subtests) |
| `tests/test_prestige_phase2.py` | 19/19 passed |
| `tests/test_prestige_multiplier_audit.py` | 5/5 passed |
| `tests/test_prestige_blocker_fixes.py` | 10/10 passed |
| `tests/test_prestige_inventory_fix.py` | 22/22 passed |
| `test_timed_ownership.py` (root-level, 11,567 lines) | 242/247 passed — 5 failures are **pre-existing**: they test a legacy automatic Prestige I–V role-grant/sync behavior that PR #150 (already in this base) deliberately removed ("Blocker 2: legacy automatic I–V grant path removed"); these specific tests were never updated to match and fail identically with or without this changeset |

**Known test-environment quirk (not a code defect):** running the five
`tests/test_prestige_*` / `scripts/test_prestige_one_free.py` files together
in one `pytest` invocation produces dozens of spurious failures from a
shared-SQLite-file / module-import-order collision between the files. Each
file passes cleanly (as above) when run on its own, which is how they were
verified. Worth fixing in the test suite itself at some point, but out of
scope for this fix set.

## Known limitations of this partial delivery

- No independent review pass has been done yet on this diff — that's planned
  before final delivery, not before this interim package.
- The two pre-existing failing areas above were investigated enough to
  confirm they're baseline, not touched further (that's test/legacy-code
  cleanup, not a launch-blocking defect, and out of scope for this set).
- `#151` (User-Install security) and `#152`'s remaining content beyond the
  one M1 hunk already ported have not been reconciled yet.
- Inventory emoji resilience, the COLORS button emoji swap, the Prestige
  confirmation message rewording, and the Inventory Designer avatar preview
  fix are not in this package — still pending.

## Suggested follow-up (not done, no action taken)

- `prestige.py` and `shop.py` at the repository **root** (not under `utils/`)
  appear to be orphaned duplicates — nothing in the codebase imports them as
  bare modules (everything uses `from utils import prestige`/`shop`). Verified
  by grep; not deleted, per your instruction — flagging only.
- `_equip()` in `tools/alias_probes/p8_acceptance.py` is confirmed dead (zero
  callers, confirmed via both direct source search and Graphify's call
  graph at this exact commit). Not deleted, per your instruction.
- Two compiled `.pyc` files (`__pycache__/database.cpython-312.pyc`,
  `dashboard/__pycache__/app.cpython-312.pyc`) are checked into git. Harmless
  but unusual; consider a `.gitignore` entry at some point. No action taken.

No pushes, PR changes, merges, deployments, or production/live-Discord
actions were performed. All work is local, against an isolated clone.
