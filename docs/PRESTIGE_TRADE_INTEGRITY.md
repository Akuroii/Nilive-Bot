# Prestige / trade integrity verification

Date: 2026-12-02 UTC. Baseline: d9f2046144a8024255908d46d1488d82d5001015.
Working branch: arena/23344c27-nilive-bot. No production, Discord, schema,
economic-policy, deployment, merge, or PR #151 changes.

## Preflight

Before editing, branch and full HEAD matched the authorized values; tracked diff
and porcelain status (including all untracked files) were empty. Thus the workspace
was exactly the baseline, not PR #151's changes. GitHub reported PR #151 OPEN,
Draft, head 2dc9201487769864ce318352755850e721d1cd39.

## Changes and evidence

- B1 (`cogs/shop.py`): after defer, both committed-purchase success and
  PrestigeError use `Interaction.edit_original_response`, supported by discord.py
  2.7.1. Failed acknowledgement cannot proceed to purchase. The new suite tests a
  real committed SQLite purchase followed by a rejected duplicate/pre-commit
  failure; purchase count, balance, original-response edits and no error followup
  are checked. The phase-2 fake now explicitly models defer and prohibits a
  second initial response.
- B2 (`cogs/trade.py`, `utils/trade_engine.py`): filter Prestige from the Inventory
  offer picker before option limits; reject its persisted item type inside the
  authoritative trade transaction regardless of equipped metadata. Tests cover
  all six tiers, equipped/unequipped, both transaction directions, unchanged
  inventory/balance and no trade history, plus a mixed picker retaining Apple.
  Forged/manual/stale offers cannot bypass the settlement check.
- M1 (`utils/prestige.py`): reserve the SQLite writer with BEGIN IMMEDIATE before
  inspecting the activation; a newer activation returns without touching either
  record. Old/orphan VI cleanup remains atomic. Tests cover newer/old/orphan
  state and an overlapping writer replacing activation while expiry starts.
  Malformed inventory metadata is preserved, and SQL errors roll back rather
  than partially committing activation deletion.
- M2 (`utils/prestige.py`): isolated synthetic reproduction of the described
  legacy case (stored levels.prestige=6, configured VI role held, no activation
  or inventory, live mocked fetch confirms full unboost) failed before the fix:
  the early return left the VI role. Cleanup now recognizes role-only holders,
  preserves stored legacy level state and other I-V roles, retains other-system
  entitlement checks, and fails closed for duplicate role mappings. Additional
  tests preserve role on partial/still boosting, failed fetch, shared entitlement
  and duplicate mappings. No real Akuroi record was accessed: the actual account's
  complete historical state cannot be verified from this synthetic reproduction.

## Regression commands and results

Tests run against the implementation patch on the baseline, then repeated after
commit. See delivery/PR for the exact tested commit SHA. Python 3.11 isolated
`.venv`, discord.py exactly 2.7.1, aiosqlite 0.19.0. No requirements changes.
Each command below exited 0; counts are executed results, not function counts:

| Command | Result |
|---|---|
| `.venv/bin/python tests/test_prestige_trade_integrity.py` | 9 tests OK |
| `.venv/bin/python -m unittest discover -s tests -p test_prestige_blocker_fixes.py` | 10 tests OK |
| `.venv/bin/python tests/test_prestige_inventory_fix.py` | 22 tests OK |
| `.venv/bin/python tests/test_prestige_sync_fix.py` | 15 tests OK |
| `PYTHONPATH=. .venv/bin/python tests/test_prestige_phase2.py` | 19 tests OK |
| `.venv/bin/python -m pytest -q tests/test_trade_public_refresh.py` | 16 passed |

Total: 91 executed passing tests, with 24 rejected Prestige settlement combinations
inside one parameter loop. `git diff --check` and AGENTS.md/CLAUDE.md equality pass.

Red-phase evidence: after correcting two initial test-fixture errors (member IDs
instead of member objects and an invalid empty reciprocal offer), the original
implementation produced five failures and one pass in the initial six-test suite:
confirmation, picker, settlement, stale expiry, and role-only legacy unboost all
failed. The phase-2 fake initially lacked defer, an environment/mock issue repaired
without weakening its assertions. Direct execution of the blocker module only
imported it (no main entry point); the reported 10 tests come from unittest discovery,
not that initial no-op. Initial phase-2 invocation without PYTHONPATH could not
import database; all reported results use the corrected command above.

## Remaining risks / boundaries

No live Discord API/hierarchy/rate-limit behavior is proven. Existing full-unboost
cleanup spans database changes and Discord role removal; API failures can leave a
stale role requiring retry, and broader reboost/full-unboost coordination is not
redesigned here. Expiry now holds SQLite's writer reservation during its short
read/delete transaction; lock timeout errors propagate rather than silently
committing partial state. Malformed metadata and ambiguous duplicate mappings
remain fail-closed for manual review. Existing post-commit receipt/ledger failures
are not economic rollbacks. No migration, backfill or legacy economic-state rewrite
was performed. Pytest emits audioop/plugin fixture-scope deprecation warnings.
