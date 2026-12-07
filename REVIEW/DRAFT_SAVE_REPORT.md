# Draft Save Implementation Report (I1 closure)

**Branch:** `arena/5915593c-nilive-bot` · **Date:** 2026-12-06 · **Status: implemented + fully tested; awaiting your Phase A review before Phase B.** Nothing deployed, nothing merged.

Design: `REVIEW/DRAFT_SAVE_DESIGN.md` (approved D-A/D-B/D-C with conditions). This report maps every condition to its implementation and to executed evidence.

## 1. Approval conditions → implementation

| Condition | Implementation | Evidence |
|---|---|---|
| **D-A**: Presentation-first drafts save; empty drafts are clearly not-publish-ready | `empty_roster` + min-side count checks no longer 400 at save; `draft_problems` returned | `test_empty_roster_saves_as_draft`, `test_presentation_only_draft_saves_and_cannot_publish` |
| D-A: `Auto-saved ✓` only after confirmed write | badge only rendered from the server's post-`db.commit()` read-back record | code path + `test_shop_designer_live_ux.js` (badge asserts) |
| D-A: `hasMeaningfulDraft` still blocks empty-content auto-save | **untouched** | existing live-ux assertions (no save request without meaningful content) |
| D-A: Preview/Publish still reject product-less or non-commercial designs | **untouched** strict `validate_design` at both call sites | `test_presentation_only_draft_saves_and_cannot_publish` (400 `publication_validation_failed`, `empty_roster`, **Discord send never attempted**) |
| D-A: no other product/price/Discord-limit validation weakened | integrity + hard-max checks stay 400 at save | `test_integrity_checks_still_reject_at_save`, `six_menus` case (400 `action_menu_count`) |
| **D-B**: `draft_problems` derived at read from current catalog, never stored | GET runs the shared validator over a **single batched** catalog read (`_rows_by_id` union); nothing written to DB | `test_catalog_changes_reflected_in_derived_draft_problems` (product deleted after save → `unknown_product` appears at read) |
| D-B: no N+1 | one `IN (…)` query for all designs | code: `api_shop_designs_list` batched `wanted` set |
| D-B: never trust client-side `draft_problems` as protection | it is display-only; Preview/Publish always re-validate server-side | the publish-400 cases above run against a saved design the UI marks not-ready |
| D-B: consistent readiness across save/load/preview/publish | one validator everywhere; same `{code,path,message}` shape in `problems` and `draft_problems` | checklist item renders the same messages the server enforces |
| **D-C**: split Draft Save / Publish-Ready; strict commercial gate at Preview/Publish | `validate_design(..., deferred=…)` used **only** at the save call site | `scripts/test_shop_designer_draft_cycle.py` (6 tests, below) |
| D-C: real Flask + SQLite cycle test: incomplete save → reload → complete → preview → publish | `test_full_cycle_incomplete_save_reload_complete_preview_publish` + two-select-menu variant | ran green (below) |
| D-C: update affected tests without deleting/weakening protections | 4 assertions updated to the approved new behavior (§3); all security assertions kept | full matrix green |

## 2. Changed files (7)

| File | Change |
|---|---|
| `utils/shop_publisher.py` | `validate_design` / `validate_action_entries` gain optional `deferred` list: completeness problems (min-side of `empty_roster`, `action_entry_count`, `action_menu_count`, `action_menu_entry_count`) are collected there instead of blocking. Hard maxima + every integrity check unchanged. Strict callers (Preview, Publish, 139 unit tests) pass nothing → **byte-identical behavior** |
| `dashboard/api/shop_designs.py` | Save calls the validator in draft mode → 200 `{"success", "design": <read-back>, "draft_problems": [...]}`; GET attaches derived `draft_problems` per record (one batched catalog read). 400 envelope, permissions, CSRF, `unknown_design` indistinguishability untouched |
| `dashboard/static/js/shop-designer.js` | Auto-save badge: `Auto-saved ✓` / `Auto-saved (draft — not publish-ready)` / `Auto-save failed: …` (real failures stay red + dirty). Manual Save strings unchanged. Options carry derived `draft_problems` for the checklist |
| `dashboard/static/js/shop-publications.js` | Readiness checklist gains one item: design completeness (✗ with the blocking messages / ✓ passes / ⚠ "re-checked on the server" when unknown). Reason line says `Not publish-ready…` instead of `Ready…` for incomplete drafts. Publish gating logic itself unchanged (server refuses regardless) |
| `scripts/test_shop_designs_api.py` | 4 assertions updated to the approved new behavior (§3); +1 new test |
| `scripts/test_shop_designer_draft_cycle.py` | **NEW** — 6 integration tests on real Flask + real SQLite, full cycle + negatives (§4) |
| `scripts/test_shop_designer_live_ux.js` | +5 checks: draft badge on incomplete save, plain `Auto-saved ✓` when complete, failure path kept, checklist completeness item, honest fallback |

**No schema change.** `shop_designs` untouched; `design_json` shape untouched (no status key added anywhere).

## 3. Contract-change inventory (exactly as approved, +1 discovered during testing)

| Test assertion | Before | After |
|---|---|---|
| `test_save_reuses_the_design_problem_codes` — `empty_roster` case | 400 at save | moved to new `test_empty_roster_saves_as_draft` (200 + `draft_problems`) |
| `test_select_menu_counts…` — `empty_menu` case | 400 `action_menu_entry_count` | 200 + `draft_problems` (row count 2→3 documented) |
| `test_two_select_menus…` — `assertIn("action_menu_entry_count", codes)` | in `problems` | `assertNotIn` (moved to draft semantics; the structural `invalid_menu_index` still blocks the save — nothing persisted) |
| `test_list_returns_full_records…` — record key set *(discovered during execution)* | 6 keys | +`draft_problems` (the approved additive GET key; the assertion literally enumerated the key set) |
| Everything else in the 27-test designs suite + 139 validator tests + all other suites | — | **unchanged** |

## 4. Executed results (2026-12-06, real runs)

```
NEW  scripts/test_shop_designer_draft_cycle.py          → Ran 6 tests — OK
       · full cycle: incomplete save (200+draft_problems) → reload (derived) →
         complete (200, []) → preview (200, shop_buy_* built) → publish 201
         (two-phase warning-ack round trip; Discord faked at the REST boundary only)
       · presentation-only draft saves; publish refused 400 (empty_roster);
         Discord send NEVER attempted
       · two-select-menus unfinished (menu 2 empty) saves; publish refused;
         after completion preview shows shop_buy_sel_0_0/_0_1 and publish 201
       · unknown_product / entry_not_in_roster still 400; catalog deletion is
         reflected in read-time draft_problems; CSRF 403; unknown_design 404; anon 401
JS   PATH=…/nilive-test-env/bin:$PATH bash scripts/run_js_tests.sh   → 35 harnesses passed
     (live-ux now 31 checks)
PY   scripts/test_shop_publisher.py                     → 139/139
     pytest scripts/test_shop_publisher_api.py          → 21
     pytest scripts/test_shop_designs_api.py            → 27 (was 26 + 1 new)
     pytest scripts/test_shop_select_menus.py           → 5
     pytest scripts/test_shop_select_dispatch.py        → 10
     pytest scripts/test_shop_options.py                → 5
     pytest scripts/test_shop_publications.py           → 23
     pytest scripts/test_shop_publication_reconcile.py  → 30
     pytest scripts/test_shop_failed_publication_unpublish.py → 9
     pytest scripts/test_free_shop_items.py             → 24 (20 subtests)
```

Notable: the strict commercial gate even caught the test's own `{{product.name}}` at message level and demanded the real `warning_token` acknowledgment before publishing — proof the Publish path enforces everything it did before.

## 5. Remaining limitations / notes

- **Publish button** stays enabled for incomplete saved designs (as approved in §6 of the design doc): the checklist + reason line state "Not publish-ready", and the server refuses with the same codes. If you prefer the button itself disabled in that state, that is a one-line gate change — say so at review.
- Warning-ack publishing (200 `requires_warning_ack` → resend with `warning_token`) is unchanged and now covered by the cycle test.
- The local demo server (`Smoke dashboard` preview, port 8077) was restarted with this code; auto-save there shows the new badge states.
- Real Discord publish/purchase remains untested live (D5) — unchanged scope.

## 6. I1 — closed

The save failure on incomplete drafts is gone (drafts persist), **nothing is hidden** (draft badge + checklist + server-side refusal), and the commercial gate at Preview/Publish is byte-identical to before. Phase B remains blocked until your review of this report and the whole Phase A state.
