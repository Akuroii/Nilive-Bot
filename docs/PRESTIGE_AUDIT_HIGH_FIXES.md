# PR #152 — H1/H2/H3 targeted repair

Baseline: `0e353d5938edf66d415e96c57e03b868f1299d87`.
Branch: `arena/23344c27-nilive-bot`. Date: 2026-12-02 UTC.
No schema/economic changes, production data access, deployment or merge.
PR #151 is read-only throughout; its expected head is
`2dc9201487769864ce318352755850e721d1cd39` (OPEN, Draft).

## Runtime inspection and repair

### H1: lifecycle serialization and guarded cleanup

The runtime Shop calls `utils.prestige.activate_booster_prestige`; the Boost cog
calls `handle_vi_full_unboost`, then role reconciliation. Equip/unequip and role
sync already use `utils.equip_engine.slot_lock`. Activation was the missing
participant. Creation/replacement searches found one runtime activation INSERT
in `utils/prestige.py`; replacement uses `_reconcile_vi_activation` then that
INSERT, followed by an atomic inventory UPSERT. Root `prestige.py`/`shop.py` are
stale, unimported duplicates, not the `main.load_cogs` runtime. The direct INSERT
in `scripts/verify_runtime_path.py` seeds its temporary verification database;
the inventory backfill is offline, not runtime activation creation.

Activation now takes the member slot **before** resolving current member state
and before its SQLite transaction. Full-unboost captures a cutoff before waiting,
then acquires the same slot and fetches the authoritative member **inside** it.
It fetches again after independent entitlement checks. Only then does it acquire
BEGIN IMMEDIATE, re-read the current activation and VI inventory, veto a newer
activation/ownership or a cached reboost during writer-lock wait, and delete
conditionally using the activation timestamp and exact current inventory IDs,
metadata and update stamps. No Discord awaits occur inside the write transaction.
Exceptions/early returns before commit roll back on connection close.

The role sync cleanup branch delegates to the same already-locked helper rather
than nesting the slot lock or retaining its old unconditional delete path. A
caller's cached effective tier cannot authorize destructive cleanup. Activation,
cleanup, role sync and equip follow the same slot-before-writer order.

Important entitlement detail: after rejecting duplicate Prestige role mappings,
VI's role cannot also map to another Prestige tier. The helper retires the
Prestige family for this role check (all **other systems** still checked). This
avoids an entitlement reader calling destructive `get_effective_prestige` before
the guarded transaction. A real-entitlement-reader regression verifies this.

Before role removal, live status, independent entitlement and activation are
checked again outside the transaction. A reboost/failed verification preserves
the role and reports partial if database cleanup has already committed.

### H2: committed purchases versus receipt delivery

`purchase_prestige` returning is the commit boundary. Currency config, embed
construction and normal original-response editing are inside a post-commit
receipt-only handler. Failure attempts the exact plain-text message:

`Purchase completed. Check /inventory.`

It tries original-response editing, then an ephemeral followup if editing is
unavailable. If both transports fail, it logs internally, does not retry purchase,
and does not send failure text. Technical exceptions stay in internal logs.
Unexpected pre-commit exceptions use a generic *unconfirmed* message, never raw
exception text. Known PrestigeError rejections retain their normal response.
SQLite-trigger failure tests verify economic rollback and no false success.

### H3: honest partial outcomes and existing retry discovery

Inspected `record_role_retention` / `reconcile_role_retentions` and the timed
ownership rollback markers. They encode booster-retention or delivery-operation
semantics, not a general-purpose Prestige deletion queue. Reusing them here could
apply the wrong entitlement/removal rules, so no new marker or schema is invented.

The existing `Boost.on_ready` scans configured VI role holders even when the
activation has already gone; member events also invoke reconciliation. The
role-only cleanup support from PR #152 is reused to allow retry on those paths.
Hierarchy rejection, HTTP exception, verification failure or a newly detected
reboost returns `removed=False, partial=True, state_removed=True, stale_roles=[id]`
with a role_error and a retry-discovery description; it logs the unresolved role.
A successfully retained independent entitlement is distinguished as
`role_preserved=True`, not called an API failure. Tests retry after hierarchy/API
failure with the database rows already gone, without granting ownership again.
This is **event/reconnect-driven discovery**, not a guaranteed periodic queue.

## Regression evidence

Environment: isolated .venv, Python 3.11, discord.py 2.7.1, aiosqlite 0.19.0.
Production requirements unchanged. Commands were run as separate subprocesses so
module-level temporary database fixtures cannot leak between suites. The exact
commit and final verification are in the PR handoff; pre-commit runs are against
the baseline plus the repair diff, not attributed to a clean baseline SHA.

### New regressions

`.venv/bin/python tests/test_prestige_audit_high.py`: **15 tests, exit 0**.

The initial 11 tests all failed against the original production code. The final
suite copied into an isolated `git archive 0e353d5` tree additionally tests role
sync, writer availability during Discord awaits, final-check reboost, and the
real entitlement reader. On unchanged baseline the final suite reports **15 run,
14 failures / 1 pass, exit 1**; on the repaired tree all 15 pass. This is a copied
test-only overlay, not a baseline branch modification.

Deterministic races use asyncio events/observed lock acquisition and independent
SQLite connections, not timing sleeps. Cases include: reboost while queued for
slot_lock; replacement activation and inventory during external checks; activation
waiting for the same slot; sync reusing cleanup without deadlock; reboost during
the last entitlement check. Post-commit tests inject currency/Embed/edit failures,
including both response transports unavailable, and assert exactly one purchase,
correct persisted balance/tier/XP/diamonds/history/inventory and recovery text.

### Existing suites

| Exact command (repository root) | Observed outcome |
|---|---|
| `.venv/bin/python tests/test_prestige_trade_integrity.py` | exit 0, 9 tests |
| `.venv/bin/python -m unittest discover -s tests -p test_prestige_blocker_fixes.py` | exit 0, 10 tests |
| `.venv/bin/python tests/test_prestige_inventory_fix.py` | exit 0, 22 tests |
| `.venv/bin/python tests/test_prestige_sync_fix.py` | exit 0, 15 tests |
| `PYTHONPATH=. .venv/bin/python tests/test_prestige_phase2.py` | exit 0, 19 tests |
| `.venv/bin/python -m pytest -q tests/test_trade_public_refresh.py` | exit 0, 16 passed |
| `PYTHONPATH=. .venv/bin/python tests/test_prestige_multiplier_audit.py` | exit 0, 5 tests |
| `.venv/bin/python -m unittest discover -s tests -p test_dashboard_streak_prestige_mvp.py` | exit 0, 15 tests |
| `.venv/bin/python tests/test_boost_event_path.py` | exit 0, 15/15 checks |
| `.venv/bin/python tests/test_boost_member_level.py` | exit 0, 18/18 checks |
| `.venv/bin/python -m pytest -q test_boost_role_race.py test_pr107_slot_races.py test_inventory_timed_expiry.py` | exit 0, 26 passed |
| `.venv/bin/python test_role_retention.py` | exit 0, 25 tests |
| `.venv/bin/python test_delivery_safety.py` | exit 0, 16 tests |
| `PYTHONPATH=. .venv/bin/python scripts/test_inventory_actions.py` | exit 0, 36 tests |
| `PYTHONPATH=. .venv/bin/python scripts/test_inventory_panel.py` | exit 0, 30 tests |
| `PYTHONPATH=. .venv/bin/python scripts/test_inventory_six_tabs.py` | exit 1, 8 passed / 1 baseline failure |
| `.venv/bin/python -m pytest -q test_timed_ownership.py` | exit 1, 242 passed / 5 failures, 5 subtests passed |

The five timed-ownership failures were individually rerun against an isolated
unchanged baseline: **same five failures**, exit 1. Node IDs (append each to
`.venv/bin/python -m pytest -q`):

- `test_timed_ownership.py::CrossSystemRoleOwnershipTests::test_3_old_prestige_tier_role_is_removed_without_shop_ownership`
- `test_timed_ownership.py::SystemToSystemRoleOwnershipTests::test_3_old_prestige_tier_role_is_still_removed_without_another_grant`
- `test_timed_ownership.py::SystemToSystemRoleOwnershipTests::test_3_old_prestige_tier_role_shared_with_a_live_twitch_session_is_kept`
- `test_timed_ownership.py::GrantLevelExclusionTests::test_prestige_switch_keeps_a_role_the_effective_tier_also_grants`
- `test_timed_ownership.py::GrantLevelExclusionTests::test_prestige_switch_still_removes_a_role_only_the_stale_tier_grants`

The six-tab failure also reproduces on unchanged baseline. These tests expect
retired grant-first I-V behavior or the old six-tab layout; not changed here.

`.venv/bin/python test_booster_rewards.py` exited 1 at its first API-validation
check: the harness's supposedly offline validator attempted a network read and
hit the sandbox restriction (SSLError); no successful live Discord operation.
A separate explicitly offline harness, on **both** current and unchanged baseline,
completed 22 checks then failed the same locked/failed message-wording assertion:

```python
# Run using .venv/bin/python -c with this code; no tracked file changed:
from unittest.mock import patch
import runpy
with patch('dashboard.utils.role_validation.validate_assignable_role', return_value=(True, None)), \
     patch('requests.sessions.Session.request', side_effect=AssertionError('offline test: network disabled')):
    runpy.run_path('test_booster_rewards.py', run_name='__main__')
```

Do not count either booster-rewards invocation as a passing suite. Pytest reports
existing audioop and fixture-loop-scope deprecation warnings. Initial comparison
runner used a symlink-resolved system Python lacking test packages; those import
failures were environment failures, then rerun with the actual venv executable.
An initial archive helper used an unsupported tar filter argument; extraction
was rerun with validated local archive paths. Neither affected source files.

### Isolated PR #151 compatibility tree

No fetch, branch switch, commit, or update to PR #151. Its 24 changed files were
read through `gh api` at exact head `2dc9201`, then composed in a temporary tree
with this repair using baseline `d9f2046` and `git merge-file -p` for overlaps.
All files merged without conflicts. Using the absolute venv Python with
`PYTHONPATH=<combined-tree>` and cwd set there:

- `<venv-python> tests/test_interaction_security.py`: exit 0, **11 tests**.
- `<venv-python> tests/test_install_context_payloads.py`: exit 0, **7 tests**.
- `<venv-python> tests/test_owner_dev_tiers.py`: exit 0, **23 tests**.

The live command verifier was deliberately NOT run. No successful live Discord
operation, bot connection or production access occurred. `git diff --check`
and byte equality of AGENTS.md/CLAUDE.md pass.

## Remaining risks

See PRESTIGE_AUDIT_FOLLOWUPS.md. In particular: Discord and SQLite are not one
atomic system; slot locks coordinate one bot process, not multiple writers.
A reboost during the final HTTP mutation cannot be made atomic here. If every
receipt transport fails, no user-visible receipt can be guaranteed, but purchase
state remains correct. Role retry depends on later events/reconnect, unchanged
mapping and role-holder discovery. No guarantee is made for unknown Medium/Low
audit findings, live hierarchy/rate limits, or the baseline failures above.
