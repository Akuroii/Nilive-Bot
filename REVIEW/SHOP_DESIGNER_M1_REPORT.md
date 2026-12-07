# Shop Designer UX — Milestone M1 Report (D1 + D4)

Branch: `arena/5915593c-nilive-bot` · Date: 2026-12-06 · Status: **complete, awaiting user review**
Scope per approved plan v2 + user rulings (F1 resolved label "Products in this design"; D2 deferred).
**No backend files touched. No schema change. No commit/PR/deploy.**

## 1. Files changed (8)

| File | Kind |
|---|---|
| `dashboard/templates/manage/shopdesigner.html` | live UI |
| `dashboard/static/js/shop-designer.js` | live UI |
| `scripts/test_shop_designer_actions.js` | test |
| `scripts/test_shop_designer_catalog.js` | test |
| `scripts/test_shop_designer_persistence.js` | test |
| `scripts/test_shop_designer_presentation.js` | test |
| `scripts/test_shop_designer_preview.js` | test |
| `scripts/test_shop_designer_select_menus.js` | test |

## 2. Actual changes

**D1 — Select Menu merge (presentation only):**
- Action-type selector is now **Buttons | Select Menu** (2 options), with a new **"Select Menu choices"** selector
  (`products` = **"Products in this design"** / `options` = "Options of one selected root product", hint
  "Applies to all Select Menus in this design.").
- Mapping is byte-stable and lossless: UI (Select+products) ↔ stored `product_select`; UI (Select+options) ↔
  stored `option_select`; Buttons ↔ `buttons`. Saved JSON `action.kind` strings are **identical to before**.
- ONE Select Menu concept: the source applies to ALL Select Menus in the design (explicit copy added).
- Switching the source follows the EXACT legacy kind-transition rules (entries cleared only when crossing
  `option_select`; option anchor cleared for non-option kinds; option-family sequence preserved).
- Inspector/validation copy renamed to "Select Menu choice"; entry label "Product in this design";
  action-help copy explains Select behavior + per-product option placeholders.
- `entry_not_in_roster` / option-family validation logic: **untouched** (no per-root tag — deferred with D2).

**D4 — product language:**
- Mode labels verbatim: **"Product cards (one Discord message)"** / **"Shop banner (static)"**.
- Hierarchy copy: `Structure: Message → Embeds → Fields…Fields are not product categories. Adding another Embed
  does not create another Discord message.` + mode hint explaining the selected mode (live-updated).
- "No category" replaces "Uncategorized" (filter option text + card badge; option value `none` unchanged).

## 3. Tests — commands, results, exit codes

| # | Command | Result | Exit |
|---|---|---|---|
| 1 | `PATH="$HOME/.cache/nilive-test-env/bin:$PATH" bash scripts/run_js_tests.sh` | **35/35 harnesses passed** | **0** |
| 2 | `OWNER_ID=999999999 ~/.cache/nilive-test-env/bin/python -m pytest scripts/test_shop_designs_api.py scripts/test_shop_publisher.py scripts/test_shop_options.py scripts/test_shop_designer_draft_cycle.py scripts/test_shop_categories_api.py scripts/test_shop_select_dispatch.py scripts/test_shop_select_menus.py -q` | **69 passed + 29 subtests** (13.9s) | **0** |
| 3 | `node --check` on every modified JS file | OK | 0 |

Baselines before M1 were identical (JS 35/35 with the same PATH; PY 69+29) — **no regression**.

## 4. Test updates (intent preserved — nothing deleted or weakened)

- All UI *drivers* updated to the new controls (`#sd-action-kind` = `buttons|select_menu` + `#sd-action-source`).
  Helper `switchAction` in persistence tests maps stored kinds → UI controls.
- **All persisted-body assertions unchanged**: `action.kind === 'product_select'/'option_select'`, ordered
  `products[]`, entry fields, `draft_problems`, CSRF — these now double as byte-stability compatibility proof.
- Message strings in assertions updated to the new UI copy ("Select Menu choice", "No category").
- **Added** (small): source-selector options assert (actions), UI↔stored mapping round-trip asserts (persistence ×2),
  D4 copy asserts against template source + `#sd-mode-hint` presence (presentation).
- Python suites: **not modified** — pure compatibility proof.

## 5. Compatibility findings / deviations

- **Old designs**: load maps `product_select`/`option_select` onto the new controls; save emits the same stored
  strings. Covered by persistence tests (load-restore + save-body assertions) and the untouched Python contract
  tests (API validates the same kinds). No stored-JSON change.
- **DOM stub limitation** (documented in the test): it does not materialize template text nodes, so the D4 copy
  strings are asserted against the template source rather than rendered text; live visual confirmation comes with
  M2's preview check.
- **Pre-existing env note (not product)**: running `bash scripts/run_js_tests.sh` WITHOUT the venv in PATH fails in
  `test_shop_designer_token_catalog.js` only (it shells bare `python3`, which has no flask). The canonical command
  (row 1) includes the PATH and is fully green. Same behavior existed before M1.
- **Deviations from plan: none.** D2 (`option_root_id`) deferred per user ruling; Validate button still present
  (removed in M2); no Refresh button exists anywhere.

## 6. Diff summary (104 insertions, 42 deletions)

- `shopdesigner.html`: +mode labels/hierarchy/hint; action row → kind(2) + source trio; entry label.
- `shop-designer.js`: +`storedKindFromUi`/`actionKindDisplay`/`updateModeHint`; unified `applyActionKindFromUi`
  on kind+source change (legacy transition rules preserved verbatim); controls/inspector/validation/help copy;
  "No category" strings.
- 6 test files: drivers + messages + 5 added assertions.

**Awaiting user review/approval before M2 (D5).**
