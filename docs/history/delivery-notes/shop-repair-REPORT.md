# Shop & Shop Designer — post-merge repair

Base: `main` @ `2a5b354` (includes PR #165 Shop Designer UX M1–M4 and PR #166).
Branch worked on: `arena/a3213bda-nilive-bot` (active). Nothing was deployed or
published; the changes are delivered as a pull request (no production access).

**Honesty about verification levels** — every claim below is tagged:

- **[browser/jsdom]** — a harness that loads the REAL template and the REAL page
  scripts and drives them through a DOM double (`scripts/support/dom_stub.js`).
  This is *not* Chromium: it does not prove pixel layout, native event ordering,
  or CSS cascade. Playwright/Chromium could not be installed in this environment
  (the browser CDN is unreachable), so no Chromium run is claimed.
- **[browser/real-dom]** — newer and stronger: the REAL template is rendered and
  the REAL page modules are mounted by the REAL `nav-lifecycle.js` registry inside
  a **jsdom** document, with a real `localStorage`, real timers and real `confirm`.
  This exercises genuine DOM semantics (event delegation, `<details>` open state,
  debounced auto-save, `HTMLSelectElement` option lists) rather than a double. It
  is still **not** Chromium: no layout engine, so pixel/CSS-cascade claims are
  still out of scope.
- **[backend]** — real Flask app, real permissions/CSRF, real publisher and
  publication service, scratch SQLite DB, **fake** Discord REST boundary.
- **[fake sender]** — a publication goes through `prepare_design` + `post_publish`
  and the resulting payload is inspected; no Discord API call ever happens.
- **[unverified]** — explicitly not tested.

---

## Priority 0 status

| # | Item | Status | Evidence |
|---|---|---|---|
| 1 | Hidden controls actually hidden | **PASS** — [browser/jsdom] | `#sd-root [hidden]{display:none!important}` added (the wrapper rules were `display:flex/grid` and beat `[hidden]`); the acceptance suite asserts the rule exists and that the settings/option-root controls start `hidden`. Verified in jsdom before/after: `display:grid` + `hidden` used to compute `grid`, now computes `none`. **Not verified in Chromium.** |
| 2 | Silent choice deletion on root/source change | **PASS** — [browser/jsdom] | Changing the choice source or the selected product now asks first, names the exact count ("…replaces the 2 configured choices…Remove 2 choices and continue?"), and declining restores the selectors, keeps every choice, and says so. Accepting performs the change. |
| 3 | Stale / falsely-valid readiness | **PASS** — [browser/jsdom] + [backend] | New read-only `GET /api/shop-publisher/designs/<id>/readiness` runs the *same* gate as publishing; the panel re-reads it on selection change and after **every** save, including repeated saves of the same design (generation-guarded). `draft_problems` in the list/save replies now also carries publish-level blockers. 20 product cards → ready:false with the real message; empty design → ready:false. Server validation was **not** weakened. |
| 4 | Child-option creation in the Shop dashboard | **PASS** — [browser/jsdom] | Optional "Parent product" selector on create (roots only) sends `option_of_id`; edit shows the fixed parent read-only; a Parent column lists "Option of <name>"; a child-count hint explains the relationship. No schema change, no conversion of existing products. |
| 5 | Per-menu Select Menu UX | **PASS** — [browser/jsdom] | Each menu is an independent group with its own visible choice list, own "Add choice", own "Add all remaining", own local `1…n` numbering and own `n/25` count; "Add all remaining" stops at 25 and a full menu says it is full. Choice IDs, values, purchase mappings, dispatch and both source semantics (products in the design / options of one root) are unchanged. |
| 6 | 20-colour publishing failure | **PASS (cause identified)** — [fake sender] | See below. **Not reproducible as a Select Menu failure**: 20 choices in one menu and 10+10 in two menus both publish through the real pipeline with a fake Discord sender. The real, reproducible hard blockers were the 20-embed product-card fan-out and the empty-message case — both now surfaced before publishing. **No real Discord publication was performed or claimed.** |
| 7 | Zero-child root survives save/reload | **PASS** — [browser/jsdom] + [backend] | The chosen root is persisted as `option_of_id` on the menu (additive field, existing shape preserved), so a menu with zero choices reloads with the same product selected. Covered by the acceptance suite and by the designs-API round-trip tests. |

---

## The "20 colours will not publish" report — cause and resolution

Reproduced with a scratch DB and a fake Discord sender through the real
`prepare_design` / `post_publish` path:

- **One Select Menu with 20 colour options → published.** One component row, all
  20 options in the outgoing payload, zero blocking errors, readiness `true`.
- **Two Select Menus with 10 + 10 → published.** Two component rows.
- So the Select Menu was **not** the blocker, and Discord's 25-options-per-menu /
  5-rows-per-message limits were never exceeded.

The failures that *could* happen, and were invisible in the dashboard:

1. **Product-card mode with 20 products** fans out one embed per product. A
   Discord message carries at most 10 embeds, so the resolver emitted
   `presentation_limit` ("The fan-out renders 20 embeds; a Discord message allows
   up to 10.") plus a `validation` error — but `draft_problems` only carried
   Step-0 completeness, so the panel said the design was fine and the publish
   route then refused it.
2. **A design that resolves to nothing** was refused with "Nothing to send"
   while readiness still reported it valid.

**Resolution:** these blockers are now part of the derived readiness in three
places — the save reply, the designs list, and a new read-only readiness route
that runs the same gate — and the panel re-reads it after every save. Publishing
still refuses exactly as before (asserted: the over-limit design returns HTTP 400
naming the embed limit). Nothing was loosened.

---

## The Select Menu change, before → after

**Before** (post-#165, M1–M4):

- One merged "Select Menu" concept with a per-design choice source, but only **one**
  choice list: `#sd-action-entries` held every entry, with a global "add to which
  menu" dropdown (`#sd-action-menu-target`) choosing the destination.
- Numbering was global over `action.entries` (`3.` in the visible list even when it
  was choice 1 of the second menu).
- `Add`/product picker lived in one shared row above everything, so adding a choice
  to "menu 2" was a two-step, easy-to-get-wrong operation.
- Collapsing was not available; a 20-choice menu was one long wall.

**After:**

- Every Select Menu is a group: `li.sd-action-menu` → heading (title, its own
  `n/25 choices`, and — for option-based menus — the product its choices come from),
  placeholder field, menu controls (↑ ↓ Remove), `ol[data-menu-choices]` holding
  **only that menu's** choices, and its own picker + **Add choice** + **Add all
  remaining** row.
- Numbering is menu-local (`1…n` in each group); the flat entry index is still what
  edits address.
- Choice rows are `<details>` summaries ("1. Colour 01"), collapsible for
  scannability; collapsing is view state only — no data is touched, and the state is
  remembered across re-renders.
- One delegated editor serves both the Buttons list and every menu's list, so the two
  cannot drift.
- Adding respects the 25-per-menu cap, a full menu disables its own add controls and
  says why, and adding to one menu never touches another.

---

## Priority 1

| Item | Status | Evidence |
|---|---|---|
| Surface the HTTP 409 root-deletion refusal | **PASS** — [browser/jsdom] | Delete now carries `hx-on::response-error="reportShopDeleteError(event)"`; the handler shows the server's own wording in a toast **and** the page status line, with a generic fallback for an unreadable body. htmx does not swap error responses, which is why the refusal used to look like a no-op. |
| Auto-save race / duplicate designs | **NOT REPRODUCED** — [browser/jsdom] | The save path was re-exercised (create → save → repeated save → selection) and no duplicate design was created; saves are serialised on a request sequence and a stale list response cannot overwrite a just-saved row. Since no race could be reproduced, **no change was made for it**; the readiness refresh was made id-independent so it does not depend on selection events. |

---

## Priority 2

| Item | Status |
|---|---|
| Step ordering (Products/catalog before Presentation) | **PASS** — the product panel is now "Step 1", above Presentation ("Step 2") and Purchase action ("Step 3"), and starts collapsed, so the steps — not a long catalog — are what you land on. Verified by document-order assertions. |
| Less scrolling / collapsible long choice entries | **PASS** — collapsed product panel + collapsible choice rows (view state only, no data loss). |
| Replace jargon (`roster`, `root`, `direct family`, `in-memory`) | **PASS** — "Ordered product roster" → "Products in this design"; "Reordering changes only the in-memory roster" → plain explanation; "Prepare/Reconcile roster" → "Prepare/Check images"; "add rostered products" → "add products in Step 1". The word "roster" is gone from the visible copy (CSS ids/classes and API field names are unchanged — the contract does not move). |
| Easier reopening of the last edited design | **PASS** — the last edited design id is remembered and **preselected** in the list, with the status line "Last edited design selected — press Load to reopen it. Nothing has been changed." Preselecting writes nothing, creates no design and overwrites no draft; a remembered id that no longer exists is ignored. |
| Mobile usability | **PARTIAL** — a `max-width: 520px` block tightens the menu groups (stacked headings, full-width pickers, 34px summary targets). **Not verified on a real device or in Chromium.** |
| No full redesign / visual identity kept | **PASS** — only additions: existing CSS variables, existing card/button classes, no new colours or fonts. |

---

## Exact commands and results

All Python commands were run from the repository root with
`export PYTHONPATH=$PWD OWNER_ID=999999999` and the isolated interpreter
`.venv/bin/python` (deps installed into that venv only).

### JavaScript (all 38 harnesses)

```
PATH="$PWD/.venv/bin:$PATH" bash scripts/run_js_tests.sh
→ 38 harness(es) passed.   (exit 0)
```

`.venv/bin` on `PATH` is required by the token-catalog harness (it shells out to
the `emoji` module). Without it that single harness fails with
`ModuleNotFoundError: No module named 'emoji'` — a test-environment failure, not
a product failure (`AGENTS.md` asks for exactly this distinction).

### Real-DOM (jsdom) acceptance harness — outside `npm test`

`scripts/browser/test_shop_designer_browser.js` is deliberately **not** matched by
`scripts/test_*.js`, so `npm test` stays dependency-free (this repo has no runtime
deps and no build step). It needs `jsdom`, which is not vendored:

```
mkdir -p /tmp/dom && cd /tmp/dom && npm install jsdom
cd <repo> && NODE_PATH=/tmp/dom/node_modules node scripts/browser/test_shop_designer_browser.js
→ 77/77 checks passed.   (exit 0)
```

It covers, against the real template and real page modules: buttons mode, Select
Menu mode, two menus x 10 choices, menu-local numbering, menu reordering,
destructive-change cancellation across the auto-save debounce, child-option
creation (create sends the parent, edit never re-sends it), readiness refresh
after auto-save, and the narrow-width CSS contract.

Selected harness counts from that run:

| Harness | Result |
|---|---|
| `scripts/test_shop_designer_acceptance.js` (new, DOM double) | 64/64 |
| `scripts/test_shop_designer_select_menus.js` (rewritten) | 44/44 |
| `scripts/test_shop_designer_actions.js` | 47/47 |
| `scripts/test_shop_designer_preview.js` | 31/31 |
| `scripts/test_shop_designer_persistence.js` | 75/75 |
| `scripts/test_shop_designer_live_ux.js` | 35/35 |
| `scripts/test_shop_designer_button_emoji.js` | 10/10 |
| `scripts/test_shop_designer_preview_save_publications.js` | 25/25 |
| `scripts/test_shop_designer_presentation.js` | 27/27 |
| `scripts/test_shop_designer_token_catalog.js` | 25/25 |
| `scripts/test_vi_legacy_edit_form.js` / `test_vi_shop_form.js` | 30/30, PASS |
| publication UI harnesses (`failed_publication_ui`, `publication_recovery_ui`, `publications_ui`, `m3_workflow_publish`) | PASS / 31/31 |

### Python

| Command | Result |
|---|---|
| `.venv/bin/python scripts/test_shop_options.py` | Ran 5 — **OK** |
| `.venv/bin/python scripts/test_shop_publisher.py` | **139/139 passed** |
| `.venv/bin/python scripts/test_shop_publisher_api.py` | Ran 21 — **OK** |
| `.venv/bin/python scripts/test_shop_designs_api.py` | Ran 27 — **OK** |
| `.venv/bin/python scripts/test_shop_product_management.py` | Ran 50 — **OK** |
| `.venv/bin/python -m pytest scripts/test_shop_publications.py -q` | **24 passed** |
| `.venv/bin/python scripts/test_shop_design_readiness.py` (new) | **All 45 checks passed** |
| `.venv/bin/python scripts/test_shop_page_option_columns.py` (new) | **All 14 checks passed** |
| `.venv/bin/python scripts/test_free_shop_items.py` | Ran 24 — **OK** |
| `.venv/bin/python scripts/test_vi_shop_api.py` | Ran 6 — **OK** |
| `.venv/bin/python scripts/test_prestige_one_free.py` | Ran 13 — **OK** |
| `.venv/bin/python scripts/test_dashboard_page_scripts.py` | **152 passed** (36 routes) |

`test_shop_publications.py` is pytest-only; the others are `python file.py`
entry points and their exit codes were preserved.

---

## What is NOT verified

- **No Chromium.** A real DOM (jsdom) is now driven end-to-end — see
  **[browser/real-dom]** — so event wiring, `<details>` state, debounced auto-save
  and `confirm` cancellation are genuinely exercised. What that still does **not**
  cover: layout/pixels, the CSS cascade, native focus and touch behaviour. There is
  no layout engine, so "does it look right on a phone" remains **unverified**; only
  the media-query contract is asserted.
- **No real Discord publication.** Every "published" statement above comes from
  `post_publish` with a fake REST boundary; the outgoing payload is inspected.
- **No Chromium / real browser.** All UI evidence is jsdom-style against the real
  templates and scripts. Layout, CSS cascade, native `<details>` toggling, mobile
  touch targets and browser event ordering are **not** verified. Playwright could
  not be installed here.
- **No production database, no deploy, no merge, no push.**
- Real-Discord components/permission errors, rate limits, and message rendering in
  the Discord client are out of scope and untested.

---

## Remaining defects / known limits

1. Reordering a *menu* re-renders the groups rather than moving nodes; correct, but
   it discards focus position inside the moved group (the surrounding scroll
   position is restored).
2. The readiness read is an extra GET per selection change and per save; it is
   cheap (no Discord call, no writes) but it is a new request pattern.
3. Two menus may not share the same choice source product *and* the same option at
   the same time — duplicate entries are still rejected (existing rule, unchanged).
4. A menu whose source product was deleted still shows its choices, flagged, and
   readiness refuses the design rather than silently dropping them.
5. The product panel is collapsed by default; an admin who expects the catalog to be
   open will have to click Step 1 once per page load (deliberate, to keep the steps
   visible).

---

## Final review — defects found in this implementation and fixed

The review of the implemented code (not a re-audit of the original bugs) found
**three real defects introduced by this work**, plus two brittle existing tests.
All five are fixed and pinned by tests.

### R1 — `row[-1]` silently changed meaning on the `/shop` page (data-display regression)

`app.shop()` appends `option_of_id` as the last selected column. Existing code
below it read `row[-1]` to mean `prestige_tier`:

```python
free_vi_ids = {row[0] for row in items if row[4] == "prestige" and row[-1] == 6}
```

After the column was appended, `row[-1]` is `option_of_id`, which is `NULL` for
exactly the root VI listings this line is looking for. **Every VI listing lost its
"While boosting; activation required" duration text and its Free price**, silently.
Fixed to `row[10]` with a comment explaining why the negative index is unsafe here.

### R2 — the Parent column could never render (dead code)

The route passed `items=[row[:-1] for row in items]`, which strips `option_of_id`,
while the template read `item[12]`. `item|length` was 11, so the column always
rendered the em dash. Fixed: the route passes the full row and the template reads
`item[11]`.

Both R1 and R2 are now pinned by `scripts/test_shop_page_option_columns.py`, which
asserts the **rendered page** (VI duration text present, Free cell selective, "Option
of <parent>" in the Parent column, parent selector offers roots only) rather than
the expression, so a future column reordering fails the test instead of production.

### R3 — three existing tests resolved product names outside the table

Adding the parent `<select>` puts every root product name earlier in the page than
the table. `test_vi_shop_api.py`, `test_free_shop_items.py` and
`test_prestige_one_free.py` located rows with a bare `html.index(name)`, which now
lands on an `<option>` (and, in one case, on the `data-parent-names` attribute).
This is the *tests* becoming wrong, not the page. Each is now scoped to start at the
first data cell, with a comment naming the cause. Their assertions are otherwise
untouched — the paid-price, Free-cell and VI-duration checks still run.

### Verified, not changed

- **Readiness endpoint authorization.** Pinned to `require_api_permission(LEVEL_OWNER)`
  — the same decorator as every neighbouring design/publication route. New tests
  assert anonymous → 401, no-permission-level → 403, disabled user → 403, and that
  another guild's owner gets **404 with no design name leaked** while that guild's
  own design list is empty. `_load_design_and_rows` filters on `guild_id=?` in the
  query itself, so the scoping is in SQL, not in a caller.
- **Readiness is read-only.** `design_readiness` → `prepare_design` →
  `_load_design_and_rows` (SELECT only) + `SP.validate_design` + `SP.preview_design`
  + `attach_prepared_emojis` (SELECT only). No INSERT/UPDATE/DELETE, no Discord
  client. Asserted by counting `shop_publications` rows before/after a readiness
  read.
- **No second validation implementation.** `design_readiness` delegates to
  `prepare_design`, and `prepare_design` now calls the one shared
  `readiness_blocking_errors()` helper. A test asserts the code of
  `design_readiness` contains no `validate_design` / `preview_design` /
  `BLOCKING_PREVIEW_CODES` of its own, and that readiness and `prepare_design`
  return identical blocking errors for a clean design, an over-limit design and an
  empty design.
- **Repeated saves refresh readiness.** Saving the *same* design id twice is
  covered both in the DOM harness (two saves → two readiness reads → the panel flips
  from refused to ready without a reload) and in the Python suite (same id, blockers
  removed, `ready` flips to `true`).
- **Child relationships.** Creation validates the parent server-side
  (`option_of_id IS NULL` **and** same `guild_id`, else 400), not just by filtering
  the UI. The edit path pins `merged["option_of_id"] = existing["option_of_id"]` and
  never writes the column, and the DOM harness asserts the edit request body does not
  even contain the key. No schema change.
- **`Add all remaining`.** Loop breaks on `actionMenuCounts()[menuIndex] >= limit`
  and pre-filters already-configured ids out of the available list, so it cannot
  exceed 25 or duplicate. Covered by the DOM harness (full menu → control disabled)
  and the existing select-menu suite.
- **Cancelled destructive change does not auto-save.** The decline branch returns
  before any draft mutation, so `refreshDirtyState()`/`scheduleAutosave()` are never
  reached. The real-DOM harness explicitly waits **past** the debounce and asserts
  the choices are still present *and* that the serialised auto-save snapshot still
  carries them.
- **Last-edited-design memory cannot overwrite anything.** `renderSavedDesigns()`
  only preselects an id that still exists, performs no Load, and the status line says
  "press Load to reopen it"; the DOM acceptance suite asserts zero non-GET requests
  are issued across a boot + preselect.

## 20-colour failure — exact trace (as requested)

Two *different* validation cases, confirmed separately with the scratch DB and fake
sender (`scripts/test_shop_design_readiness.py`):

| Configuration | Rendered output | Exact validation result |
|---|---|---|
| **1 Select Menu, 20 colour options** (the reported setup) | one Action Row, `component_custom_id: shop_buy_sel_<ctx>_0`, 20 options | `blocking_errors: []`, readiness `ready: true`, `post_publish` → `published`; all 20 options present in the outgoing payload |
| **2 Select Menus, 10 + 10** | two Action Rows | `blocking_errors: []`, `published` |
| **Product cards, 20 products in the design** (a *different* design) | 20 embeds from the fan-out | `[{code: "presentation_limit", path: "embeds", message: "The fan-out renders 20 embeds; a Discord message allows up to 10."}, {code: "validation", path: "embeds", message: "A message can carry at most 10 embeds; this one has 20."}]`; publish → **HTTP 400** |
| **Empty design** | nothing sendable | `[{code: "validation", message: "...Nothing to send..."}]`; publish refused |

**Conclusion, stated plainly:** the 20-colour Select Menu is **valid** and publishes.
It was never the failing configuration. The reproducible hard failure is the
**product-cards** configuration breaching Discord's 10-embed limit, which is a
separate design. Both blockers were previously invisible in the dashboard, which is
what made any of them look like "20 colours will not publish".
