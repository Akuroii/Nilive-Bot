# Phase A Report — Studio Shell + Live Preview + Publish Bar + Autosave

**Branch:** `arena/5915593c-nilive-bot` · **Date:** 2026-12-06 · **Status:** complete, testable unit — awaiting user review before Phase B.

## What changed (live files only)

| File | Change |
|---|---|
| `dashboard/templates/manage/shopdesigner.html` | Studio «Message First» layout: context column (designs + token catalog) / layers column (presentation + action) / sticky live-preview canvas / collapsed products panel / bottom **Publish bar**. **All 60+ existing IDs preserved**; 4 new IDs only: `#sd-autosave-status`, `#sd-publish-channel-picker`, `#sd-readiness`, `#sd-publish-reason`. |
| `dashboard/static/js/shop-designer.js` | **A2 live preview**: `scheduleAutoPreview()` debounce (default 400 ms, `data-auto-preview-ms`) hooked into `invalidatePreview()` → runs the existing `validateActionDraft()` pipeline. **A4 auto-save**: `scheduleAutosave()` debounce (default 1500 ms, `data-autosave-ms`) hooked into `refreshDirtyState()` → `performAutosave()` (same `POST /api/shop-publisher/designs` envelope + deleted-design guards as the Save button; auto-names unnamed new drafts; does NOT re-render/re-preview under the user). Both timers cleared at teardown and degrade to manual-only where no timer API exists. |
| `dashboard/static/js/shop-publications.js` | **A3 publish bar**: `#sd-readiness` checklist (4 items: saved design, publication list, channel ID, duplicate risk) + `#sd-publish-reason` line + disabled-button tooltip — **the disabled/enabled gate logic itself is byte-for-byte unchanged**; channel picker (`#sd-publish-channel-picker`) lazily loads `/api/guild/channels` on first interaction and fills the existing numeric `#sd-publication-channel` input (typed IDs still work; picker failure degrades to manual entry). |
| `dashboard/static/css/shop-designer.css` | Studio grid + autosave badge + readiness/publish-bar styles (append-only). |
| `scripts/test_shop_designer_live_ux.js` | **New harness** (26 checks): auto-preview debounce + coexistence with manual Validate; auto-save success/failure + auto-naming; readiness non-silent gates + picker fill + picker failure degradation. Runs through the REAL template + REAL modules; only HTTP faked. Auto-discovered by `run_js_tests.sh`. |
| `scripts/test_shop_options.py` | **Not Phase A UI work — clarification.** This file was modified earlier (decision D1 closure in Phase 0/1): the intentional removal of `/shop` is now asserted by a guard test, after verifying the file's existing commerce contracts match the intended behavior (5/5, exit 0). It was committed together with Phase A in commit `5417438`, which is why it appears in that commit's modified-files list. No Phase A change touched this file; no test assertion was deleted or weakened. |

## Acceptance (concept §7) — measured

| Criterion | Status | Evidence |
|---|---|---|
| A1: single-page studio layout (one screen, no navigation per item) | ✅ | Template: context / layers / live canvas / publish bar on one page; **every existing ID kept** (harnesses materialize the real template — 34/34 still pass unchanged) |
| A2: live preview from the same `POST /api/shop-publisher/preview` | ✅ | `test_shop_designer_live_ux.js`: debounced request per settled edit, rapid edits coalesce, loading/ready states identical to manual Validate, button still works |
| A3: publish bar with visible channel selector + non-silent disabled states | ✅ | Checklist states every blocking reason; button tooltip + reason line; picker fills the kept numeric input; `/api/guild/channels` reused (embed-builder contract) |
| A4: auto-save draft to `/api/shop-publisher/designs` + visible status | ✅ | One save per settled edit, auto-name for new drafts, 'Auto-saved ✓' badge, dirty mark clears, failure keeps draft dirty and is reported |
| No behavior regressions | ✅ | Full matrix green (below). **No existing test file was modified by the Phase A UI work itself**; the only test-file change in the Phase A commit is `scripts/test_shop_options.py`, the earlier D1 `/shop`-removal guard described in the table above (kept and explained, not hidden). |

## Full regression matrix (executed 2026-12-06)

```
PATH="$HOME/.cache/nilive-test-env/bin:$PATH" bash scripts/run_js_tests.sh   →  35 harnesses passed (34 baseline + 1 new)
~/.cache/nilive-test-env/bin/python scripts/test_shop_publisher.py           →  139/139 passed
pytest scripts/test_shop_publisher_api.py                                    →  21 passed
pytest scripts/test_shop_designs_api.py                                      →  26 passed
pytest scripts/test_shop_select_menus.py                                     →  5 passed
pytest scripts/test_shop_select_dispatch.py                                  →  10 passed
pytest scripts/test_shop_options.py                                          →  5 passed   (D1 guard included)
OWNER_ID=999999999 pytest scripts/test_shop_publications.py                  →  23 passed
OWNER_ID=999999999 pytest scripts/test_shop_publication_reconcile.py         →  30 passed
OWNER_ID=999999999 pytest scripts/test_shop_failed_publication_unpublish.py  →  9 passed
OWNER_ID=999999999 pytest scripts/test_free_shop_items.py                    →  24 passed (20 subtests)
```

## Preserved contracts (checked point-by-point)

- Exact UI strings asserted by tests unchanged ('Design saved.', 'Saved the submitted snapshot; newer edits remain unsaved.', 'Design deleted.', 'UNCONFIRMED', 'Preview ready…', 'Draft changed…', 'Enter a design name before saving.').
- Publish button disabled logic unchanged (disabled while list loads / after failure / on publish in flight); the checklist only *explains* it.
- `#sd-publication-channel` stays a numeric text input (tests set 19-digit snowflakes on it); the picker is additive.
- `POST /api/shop-publisher/designs` envelope, `saveRequestSequence`, `deletedDesignIds`, `actionValidationSequence` guards all reused.
- No server-side change; no `utils/` change; no `cogs/` change.

## Known limitations (documented, by design)

- `test_shop_designer_token_catalog.js` needs the venv on PATH (it spawns bare `python3` for `utils/shop_publisher.py` — pre-existing env requirement, unrelated to this phase).
- Auto features degrade to the previous manual-only behavior in environments without `setTimeout` (two catalog harnesses run this way — intentional, they test catalog rendering).
- Real Discord publish/purchase remains untested (per D5): this phase touched no publish/purchase logic.
- UI strings are still English (explicitly deferred terminology pass).

## Next (Phase B — NOT started, awaiting review)

Menu-row editor (replace `#sd-action-menus` placeholder with `sd-action-menu-row{menuIndex}-{rowIndex}` rows) + bulk add (`sd-action-bulk-add`, `sd-action-bulk-parse`), exactly per `REVIEW/UX_MESSAGE_FIRST_CONCEPT.md` §4-B.
