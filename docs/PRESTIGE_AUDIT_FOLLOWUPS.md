# PR #152 audit follow-ups (not part of the H1/H2/H3 repair)

## Independent audit findings — corrected record

The independent audit did supply M1–M3 and L1–L3. The previous statement that
those details were unavailable was incorrect. The dispositions below reflect
the re-audit of `2dc48286a17e6b3893c96d7089a11b5b3a0dfade`; Phase D implements
none of the open Medium/Low findings. They are not waived by this documentation.

| ID | Actual finding | Current disposition / evidence |
|---|---|---|
| M1 | Settlement rejects only `item_type='prestige'`; a Prestige name/metadata row with a different stored type can trade. | **Open / still present.** `utils/trade_engine.py:_trade_item_conflict` checks persisted type only. Separate decision/patch required. |
| M2 | Unexpected pre-commit errors could expose raw internal exception text. | **Fixed by Phase C**, not Phase D. `PrestigeConfirmView.confirm` logs internally and sends a generic unconfirmed message; transaction rollback and no-secret assertions are in the High suite. |
| M3 | Tests invoking `.callback` directly bypass `View.interaction_check` and do not prove PR #151 gating on those paths. | **Partially mitigated; committed-test coverage gap remains open.** Real-dispatch and combined security probes passed during re-audit, but direct-callback tests remain service/UI regressions, not security proof. No M3 test rewrite in Phase D. |
| L1 | Duplicate tier-to-role mappings can leave activation/ownership pending cleanup. | **Open / still present, intentional fail-closed behavior.** `_handle_vi_full_unboost_locked` rejects duplicates before deletion. Requires configuration repair or a separately authorized behavior change. |
| L2 | `expire_vi_activation` treats an unparseable activation timestamp as expired and deletes it. | **Open / still present.** Only parseable newer timestamps veto expiry. No timestamp-policy change here. |
| L3 | Above 25 filtered items, manual `AddItemModal` fallback lacks the picker filter. | **Partially mitigated / open UI gap.** Modal checks ownership/quantity; settlement rejects canonical Prestige type, but M1 remains. No trade changes here. |

## Phase D — H1 orchestration repair and caller inspection

Baseline: `2dc48286a17e6b3893c96d7089a11b5b3a0dfade`. The actual
`Boost._reconcile_prestige` called the authoritative cleanup and then undid its
protection through a cache-based effective-tier lookup. `sync_prestige_roles`
already ignores its compatibility `effective_tier` argument and performs its own
locked, live full-unboost checks. Phase D therefore removes that redundant getter
from the orchestration, rather than adding a trust flag, changing Discord's cache,
or adding API reads to every economic multiplier lookup. Both lifecycle stages
now use their existing authoritative helpers; a failed fetch cannot be followed
by the stale-cache getter. No lock or transaction changes are needed.

All direct runtime getter/reconcile callers were inspected:

- `cogs/boost.py:_reconcile_prestige`: the verified-cleanup -> stale-getter chain;
  repaired here. `on_ready`, `on_member_update`, and departure reconciliation
  route through it.
- `utils/prestige.py:get_effective_prestige_multipliers` and `equip_prestige`:
  multiplier/eligibility reads, not a follow-on tier computation required by
  cleanup. Equip already owns the member slot; adding a lock to the generic
  getter would risk recursion. Left unchanged.
- `utils/rank_card_data.py:get_rank_card_data`, `cogs/leveling.py` leaderboard
  and Prestige status, and `utils/timed_ownership.py:prestige_role_entitled_ids`:
  cached/interaction context readers, not this authoritative cleanup chain.
  Phase C already excludes the retiring Prestige family during VI cleanup's
  other-system entitlement checks, so those checks cannot re-enter the getter.
- `_reconcile_vi_activation` is called by the generic getter and VI activation.
  Activation already follows member-slot -> resolve member -> SQLite writer,
  with no Discord await in the write transaction; unchanged.
- Root `boost.py`, `prestige.py`, `leveling.py`, and `shop.py` are stale duplicates,
  not the loaded `cogs.*`/`utils.*` runtime. Script callers are isolated verification
  harnesses, not additional production lifecycle orchestrators.

**Boundary:** the general effective-tier getter remains cache-based and may
reconcile activation state. This narrowly scoped patch removes the destructive
post-verification call from Boost; it does not create a global authoritative
snapshot API or claim every arbitrary stale-cache read elsewhere is redesigned.
Any broader getter/reader authority policy needs separate review.

Regression command (local Discord doubles and an isolated temporary database):

`.venv/bin/python tests/test_prestige_boost_orchestration.py`

At the exact baseline plus only the new test file: **8 run, 4 failed / 4 passed,
exit 1**. Failures: real orchestration, reconnect and member-update preservation
with a live booster/stale non-booster cache, plus failed-fetch preservation.
Genuine full-unboost cleanup and partial-boost cases passed already. After the
repair: **8 passed, exit 0**. Tests assert exact unchanged inventory/activation,
no role removal, no cache mutation, and no later effective-tier getter call.
The existing 15 High regressions and 91 PR #152 regressions are preserved and
rerun; exact final commands/results and commit are in the Phase D PR handoff.

Phase D test commands (isolated venv, discord.py 2.7.1; all outbound connections
blocked through a temporary `sitecustomize` guard supplied via PYTHONPATH):

| Arguments to `.venv/bin/python` | Phase D result |
|---|---|
| `tests/test_prestige_boost_orchestration.py` | exit 0, 8 tests |
| `tests/test_prestige_audit_high.py` | exit 0, 15 tests |
| `tests/test_prestige_trade_integrity.py` | exit 0, 9 tests |
| `-m unittest discover -s tests -p test_prestige_blocker_fixes.py` | exit 0, 10 tests |
| `tests/test_prestige_inventory_fix.py` | exit 0, 22 tests |
| `tests/test_prestige_sync_fix.py` | exit 0, 15 tests |
| `tests/test_prestige_phase2.py` | exit 0, 19 tests |
| `-m pytest -q tests/test_trade_public_refresh.py` | exit 0, 16 passed |
| `tests/test_boost_event_path.py` | exit 0, 15/15 checks |
| `tests/test_boost_member_level.py` | exit 0, 18/18 checks |
| `-m pytest -q test_boost_role_race.py test_pr107_slot_races.py test_inventory_timed_expiry.py` | exit 0, 26 passed |
| `scripts/test_vi_lifecycle.py` | exit 1, 38 tests run, 4 failing assertions (including subtests); not a green suite |

The VI lifecycle harness exposed two missing `fetch_member` doubles: its listener
and reconnect tests previously passed because the unsafe cached getter deleted
activation after the live helper failed verification. Their local doubles now
provide an authoritative result; no cleanup assertions were removed or weakened.
Before correcting those doubles the repaired tree produced 7 failure assertions;
the unmodified baseline produced 4. With the doubles corrected the repaired suite
has the same remaining failure cases as baseline: old automatic role switching,
activation-only mutation snapshots that exclude new inventory ownership, and
stock-loop subtests observing those inventory mutations. Exact subtest counts
can vary with second-resolution update timestamps. No unrelated production
behavior or legacy assertions are changed to make this suite pass.

Combined-tree Phase D validation uses exact PR #151 head
`2dc9201487769864ce318352755850e721d1cd39`, composed in an isolated tree (no
branch switches or PR #151 changes). See the final PR handoff for the exact
post-commit tree, security command outcomes and tested SHA. No integration GO
is claimed by this implementation; independent re-review is required.

## Observed follow-ups (severity not assigned by that audit)

- Role-removal retry is conditional on subsequent events/reconnect and the
  configured VI role/member cache remaining discoverable. There is no guaranteed
  periodic Prestige retry queue. No schema or new queue is introduced here.
- Discord state and SQLite cannot be changed atomically. Member slot locks are
  process-local. Multiple active bot writers and a reboost occurring during the
  final Discord HTTP mutation cannot receive a distributed atomicity guarantee.
- A missing cached role, malformed inventory metadata, changed/deleted role
  mappings, and unparseable legacy timestamps need separate operational review.
- Existing `sync_prestige_roles` grant-first descriptive text and the activation
  docstring's no-inventory-write sentence predate the inventory model and need a
  documentation-only cleanup; that unrelated rewrite is not included here.
- Five legacy `test_timed_ownership.py` assertions expect obsolete automatic
  I–V role switching/logging; all five fail on unchanged `0e353d5` too.
- `scripts/test_inventory_six_tabs.py` expects six tabs, while baseline already
  has the seventh Prestige tab. One failure on both baseline and repaired tree.
- `test_booster_rewards.py` is not completely offline despite its header. Its
  unmocked role validator attempts HTTP and fails in this environment. With the
  validator stubbed and HTTP explicitly disabled, 22 checks pass before the
  existing `locked and failed are reported separately` wording assertion fails
  identically on baseline and repaired trees. Do not weaken production role
  validation to make this harness pass.

These are tracked limitations/follow-ups, **not** additional changes authorized
or implemented by the High-only patch. See PRESTIGE_AUDIT_HIGH_FIXES.md for tests.
