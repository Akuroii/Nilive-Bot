# Implementation Plan — Shop Designer UX Redesign (v2, corrected)

**Status:** PLAN CORRECTION — no code changed. Awaiting explicit approval before M1. (2026-12-06)
**Baseline verified at write time:** branch `arena/5915593c-nilive-bot` · HEAD `4881e0f` *(unchanged since the audit — branch has not advanced)* · working tree: only the two untracked REVIEW deliverables (`SHOP_DESIGNER_UX_AUDIT.md`, this file) · this plan file present at `REVIEW/SHOP_DESIGNER_UX_IMPLEMENTATION_PLAN.md`.
**Target-file liveness (verified):** `dashboard/templates/manage/shopdesigner.html` is the live template of `@app.route("/shop-designer")` (`dashboard/app.py:1696`); `shop-designer.js`, `shop-publications.js`, `shop-designer.css` are loaded by that template (`data-page-module="shop-designer"`, `data-page-script`, stylesheet links). All are active runtime sources.

**Global invariants (every phase):** no database schema changes or migrations · no changes to purchase processing or purchase dispatch (`cogs/shop.py` untouched) · no changes to publication safety state transitions (`utils/shop_publication.py` untouched) · no restoring the deleted Discord `/shop` command · no changes to the legacy dashboard `/shop` page (`systems/shop.html` + its route untouched) · no broad refactoring, unrelated cleanup, or new features · backward compatibility for existing saved designs preserved · isolated tests only (FakeREST/stubs; no live Discord publishing, no production data) · no commit/PR/merge/deploy/production restart without explicit approval.

---

## 1. Locked decisions — as directed (no reinterpretation)

| # | Decision | Treatment in this plan |
|---|----------|------------------------|
| D1 | **Select Menu** — one concept, with choice of source: **Products from catalog** / **Options of one selected root product**. Source applies to the design's Select Menus **as a whole**, never per-menu. Stored action kinds and purchase dispatch unchanged. No mixed-source modes. | M1 (§3.M1). Wording used verbatim; one eligibility ambiguity flagged in §5-F1. |
| D2 | Persisting the selected option root (`action.option_root_id`) — **NOT YET APPROVED**. Concrete proposal required; explicitly pending; **not inserted into any phase**. | §2 (proposal only). |
| D3 | Category management **inside Shop Designer's existing Product Catalog area**. NOT the legacy `/shop` page. Full CRUD + assignment via the existing tested API. Reordering **deferred**. | M4 (§3.M4) — corrected file scope. |
| D4 | Labels: **"Product cards (one Discord message)"** / **"Shop banner (static)"**, with member-facing descriptions. Hierarchy copy: Message → Embeds → Fields inside an Embed; *"Fields are not product categories. Adding another Embed does not create another Discord message."* Unassigned label: **"No category"**. | M1 (§3.M1). |
| D5 | Remove the manual Validate action button. Keep automatic validation/preview after edits settle (400 ms debounce), the unified Design Check panel, clear blocking problems and warnings, and strict server-side Preview/Publish validation. Update every stale "press Validate" message. **No Refresh Preview button — not even a hidden fallback.** Test environments adapt (provide timers or invoke the test path directly). | M2 (§3.M2). |

**Additional approved UX requirements** (all in scope):
- **Workflow:** non-forced progression Products → Presentation → Purchase Action → Preview → Publish; no forced navigation after each product add; a clear **Continue to Presentation** action at the appropriate point; the user can move between sections **without losing the draft**. *(M3)*
- **Publication duplication:** preserve the existing pending/uncertain protections **exactly**. Add a **separate confirmation** only when the same saved design already has a **successfully published** publication in the same channel and the user attempts Publish again; the confirmation must explain that proceeding **deliberately creates another Discord message**. Never treat multiple Embeds inside one publication as multiple publications. Never bypass replacement, warning-acknowledgement, or recovery safeguards. **Never compare Discord channel IDs with lossy JavaScript number comparisons.** Inspect the actual API response and status values before choosing the detection (done — see §5-F2). Keep in-flight and double-submit protections. *(M3)*

---

## 2. D2 — pending proposal: optional `action.option_root_id` (NOT APPROVED — do not implement)

**Problem (verified):** the root of an Option Select is a configuration choice stored nowhere; `inferOptionRoot()` re-derives it from entries' `option_of_id`. An Option Select draft saved with **zero entries** (legal — DRAFT SAVE defers completeness gaps) loses its root on reload.

**Proposed change shape (for approval as its own decision, outside M1–M4):**
1. **Frontend save** (`shop-designer.js` → `currentDesignConfig()`): when the effective kind is Option Select, include `action.option_root_id = <rostered root id>` in the saved action **even when entries are empty**. All other persisted keys unchanged.
2. **Frontend load** (`restoreSavedDesign`): use `action.option_root_id` when present **and** it resolves to a rostered root product in the live catalog; otherwise fall back to `inferOptionRoot()`; otherwise leave the root selector empty with the existing clear copy. Old designs without the key load exactly as today (fallback = inference only).
3. **Server-side normalization** (`dashboard/api/shop_designs.py`, `api_shop_designs_save` stored-action whitelist): persist `option_root_id` only when `kind == "option_select"` and the value is a positive JSON int (same `_plain_int` rule — bools excluded). Other kinds: drop the key.
4. **Server-side validation** (`utils/shop_publisher.py` → `validate_action_entries`): if `option_root_id` is present and is not an int → integrity problem (400 at save, e.g. `invalid_option_root`); if it resolves to a missing row, an option row (`option_of_id` set), or a root outside `products[]` → derived **`draft_problems`** at READ (D-B contract: derived, never stored) so the editor degrades gracefully; entries remain the enforcement truth (`option_select_multi_family`, `entry_not_in_roster` unchanged).
5. **Old designs:** nothing rewrites stored rows; the key is optional and additive; `kind`/entries/menus wire format untouched; re-saving an old design simply starts writing the key.
6. **Why no database schema migration:** `shop_designs.design_json` is a TEXT column holding a JSON document; this adds a JSON key only — no table, column, index, or constraint changes; no `ALTER TABLE`, no migration code.
7. **Tests needed (when approved):** (a) empty-entries Option Select save → reload restores the root; (b) legacy JSON without the key loads via inference and re-saves cleanly; (c) round-trip persistence suite (`test_shop_designer_persistence.js`) extended; (d) server rejects non-int root; (e) deleted/non-rostered root surfaces in `draft_problems` at read; (f) `test_shop_designs_api.py` + `test_shop_publisher.py` stay green.

**Files that WOULD be touched if approved:** `dashboard/static/js/shop-designer.js`, `dashboard/api/shop_designs.py`, `utils/shop_publisher.py`, tests. **Not part of any milestone below.**

---

## 3. Corrected implementation phases

Phase-gated: **M1 → stop/report/approve → M2 → stop/report/approve → M3 → stop/report/approve → M4**. After each phase the report contains: exact files changed · actual test commands and results (command + exit code) · compatibility findings · remaining issues or deviations. **No next phase without explicit user approval.**

### M1 — D1 + D4 (Select Menu model + presentation labels)

**Scope**
- `#sd-action-kind` becomes two options: **"Buttons"** | **"Select Menu"**. A new source control appears for Select Menu: **"Choice source (applies to all Select Menus in this design)"** with options **"Products from catalog"** | **"Options of one selected root product"**. No per-menu sources. No mixed modes.
- **Mapping is presentation-layer only** — stored kinds unchanged:
  - load: `product_select` → Select Menu + Products; `option_select` → Select Menu + Options (root selection behaves exactly as today, including inference).
  - save: Select Menu + Products → `product_select`; Select Menu + Options → `option_select`.
- D4 labels verbatim: **"Product cards (one Discord message)"** — *"Product-specific embeds are repeated within one Discord message."*; **"Shop banner (static)"** — *"A shared static presentation without product-specific tokens."*; unassigned products → **"No category"** (filter option + product chip).
- Hierarchy copy (Presentation panel + embed rail area): Message → Embeds → Fields inside an Embed; *"Fields are not product categories. Adding another Embed does not create another Discord message."*
- Member-facing hint line on the action panel ("Members will see …") and the existing multi-product content-token hint (mirrors the server warning at edit time).

**Files (expected):** `dashboard/templates/manage/shopdesigner.html`, `dashboard/static/js/shop-designer.js`, `dashboard/static/css/shop-designer.css` (label/hint styling only, if needed). **Zero backend files.**

**Tests:** update `scripts/test_shop_designer_catalog.js` (kind values → new mapping), `test_shop_designer_actions.js`, `test_shop_designer_select_menus.js`, `test_shop_designer_presentation.js` (labels/copy), `test_shop_designer_persistence.js` (**new mapping round-trip**: saved `kind` strings byte-stable), `test_shop_designer_preview.js`, `test_shop_designer_live_ux.js`, `test_shop_designer_button_emoji.js`. Server-side suites (`test_shop_designs_api.py`, `test_shop_publisher.py`, `test_shop_select_dispatch.py`, `test_shop_select_menus.py`, `test_shop_options.py`) run **unchanged** as the compatibility proof. Full `bash scripts/run_js_tests.sh` green.

**Compatibility risks:** mapping bugs (mitigated by round-trip tests both directions + server remaining the validator); DOM value changes breaking harnesses (updated with preserved assertion intent); saved designs must remain byte-compatible on the wire (asserted).

**Acceptance criteria:**
1. A design saved with `kind: product_select` loads as Select Menu + Products source; `option_select` loads as Select Menu + Options with root auto-selected (when inferable).
2. Re-saving produces the same stored `kind` strings and entries; republishing such a design yields wire-identical components (FakeREST payload compare).
3. The source control states it applies to all Select Menus of the design; no UI path creates mixed sources.
4. New mode labels + descriptions visible; "No category" everywhere unassigned is shown.
5. Hierarchy copy visible in the Presentation area.

### M2 — D5 (validation UX)

**Scope**
- **Remove** the manual **"Validate action"** button and its handler entirely. **No Refresh Preview button of any kind** (including hidden/timer-less fallback).
- `validateActionDraft()` remains the single automatic driver (400 ms debounce, `data-auto-preview-ms` tunable) with **stale-response protection** (`actionValidationSequence`) and error handling preserved exactly.
- **Unified "Design Check" panel** replaces the three status lines (`#sd-action-validation`, `#sd-validation`, `#sd-preview-status`): one state chip (`Editing → Checking… → Ready · N warnings → Not ready: …`) + one problems/warnings list. Preview warnings/tokens panels remain (preview content, not status).
- Rewrite every stale message that instructs pressing Validate ("Validate action to refresh…", "Validate when the mapping is ready", etc.) → "Updating preview…" semantics.
- **Strict server-side Preview/Publish validation untouched** (no server files).

**Files (expected):** `dashboard/templates/manage/shopdesigner.html`, `dashboard/static/js/shop-designer.js` (+ minor `shop-designer.css`).

**Tests:** update `test_shop_designer_live_ux.js` (line 126 currently clicks `#sd-action-validate` — re-aim at the automatic path: drive the debounce with timers or invoke the test path directly per the directive), `test_shop_designer_catalog.js` (line 181 asserts the button — re-aim at the Design Check panel with preserved assertion intent), `test_shop_designer_preview.js`, `test_shop_designer_persistence.js`, `test_shop_designer_actions.js`, `test_shop_designer_select_menus.js`. Test environments provide timers (`setTimeout` present in the node harness); no product code path may depend on a manual trigger. Server suites unchanged-green again.

**Compatibility risks:** harnesses that relied on manual triggering (re-aimed, not weakened); timer-less hypothetical environments lose manual preview — accepted per D5 (tests adapt to provide timers; the `hasTimers` degradation path stays as code robustness but gains **no** UI button).

**Acceptance criteria:**
1. No "Validate action" button exists in the DOM; no message anywhere instructs pressing it.
2. Editing any field produces exactly one `/api/shop-publisher/preview` request per 400 ms pause; stale responses never overwrite newer ones (sequence-guard test).
3. One Design Check panel shows state + problems + warnings; blocking problems still block (400/409 semantics from the server unchanged).
4. Publish/Preview still refused for product-less/non-commercial drafts — server gate verified by unchanged server suites.

### M3 — workflow improvements + publication confirmation

**Scope — workflow:** panel order/progression **Products → Presentation → Purchase Action → Preview → Publish**; a light section navigator (non-forced; scroll/focus to the section; never auto-navigates after an add); **"Continue to Presentation"** appears beside the roster count after ≥1 product added; moving between sections never loses the in-memory draft (state model unchanged).

**Scope — one message vs many publications (copy + confirm):** *Verified semantics (source: `utils/shop_publication.py`): one publication row = one Discord message (`message_payload`: content + ≤10 embeds + components). Multiple embeds live inside that one message; multiple publications are multiple messages.* Copy in the Preview header (*"Everything here publishes as ONE Discord message — multiple embeds stack inside it."*) and beside the Publish list (*"One Publication = one Discord message in #channel. Several publications = several messages."*).

**Scope — republish confirmation:** when the user presses **Publish saved Design** and the **already-loaded** publication list for the selected design contains a record with the **same channel** and `status === "published"` (verified record shape: `id, guild_id, design_id, channel_id, message_id, status, last_error, created_at, updated_at, last_published_at` — `utils/shop_publication.py:_record`), show a confirmation explaining that proceeding **deliberately creates another Discord message**; cancel sends nothing; confirm proceeds through the unchanged pipeline. Detection rules:
- Compare channel identity as **strings** (`String(row.channel_id) === String(input).trim()` / picker value strings) — **never** `Number(...) === Number(...)`. Known caveat flagged in §5-F2 (channel_id arrives as a JSON number).
- Trigger **only** on `status === "published"` (the confirmed-success state). Pending/uncertain/attention rows keep the EXISTING gating copy and behavior (`uncertainPublishContexts`, `pendingChannels`, `publishInFlight`, double-submit guards) — **unchanged and re-tested**.
- No changes to replacement, warning acknowledgement (`warning_token`), or recovery flows.

**Files (expected):** `dashboard/templates/manage/shopdesigner.html`, `dashboard/static/js/shop-designer.js`, `dashboard/static/js/shop-publications.js`, `dashboard/static/css/shop-designer.css`. **Zero backend files.**

**Tests:** update `test_shop_publications_ui.js`, `test_shop_failed_publication_ui.js`, `test_shop_publication_recovery_ui.js` (protections preserved — assertions kept); **new cases**: (a) republish-to-same-published-channel raises the confirm; cancel = zero requests; confirm = exactly one publish request (FakeREST count); (b) channel IDs compared as strings (fixture with a >2^53 snowflake); (c) pending/uncertain rows do NOT trigger the new confirm (they keep their existing blocks); (d) workflow: 3 consecutive adds never navigate; Continue appears after first add; draft intact after section jumps. Full JS suite green.

**Compatibility risks:** accidentally weakening pending/uncertain gating while adding the new confirm (mitigated: the new check is additive and re-tested against the old suites); channel-ID precision (string comparison + §5-F2 note); draft-loss regressions from section navigation (state model untouched — asserted).

**Acceptance criteria:**
1. Progression order visible and usable; no forced navigation ever; "Continue to Presentation" appears exactly when ≥1 product is rostered and never fires on its own.
2. Preview + Publish copy distinguishes one-message-with-embeds from multiple publications (screenshot evidence).
3. Same design + same channel with an existing `published` publication → confirm dialog on Publish; cancel sends nothing; confirm sends exactly one new message.
4. Pending/uncertain behaviors byte-identical to today (old UI suites green unchanged in intent).
5. No lossy number comparisons for channel IDs anywhere in the diff.

### M4 — category management inside Shop Designer's Product Catalog (D3, location corrected)

**Scope** — a focused category-management UI **inside the existing "Product catalog" card** of Shop Designer (the `#sd-catalog` section), using only the existing tested API (`dashboard/api/shop_categories.py`):
- **Create** a category (name + emoji) — `POST /api/shop-publisher/categories` (id absent).
- **Edit** (rename/emoji) — same `POST` (id present).
- **Delete** — `DELETE /api/shop-publisher/categories/<id>`; copy states products return to **"No category"** (server NULLs the links — verified behavior).
- **Assign / unassign** a product — `POST /api/shop-publisher/products/category`.
- Changes reflect **immediately** in the catalog list, per-product category chips, and the category filter (including counts).
- "No category" products remain fully accessible via the filter.

**Explicitly out of scope (per directive):** category **reordering** (deferred — the `reorder` endpoint is not called) · `systems/shop.html` and the legacy `/shop` route (untouched) · restoring the Discord `/shop` command · mounting the old `shop-publisher` page module (its category helpers are **not** reused; the small manager is built inside the designer's own module against the same API) · any new category system, table, endpoint, or schema migration · any write to product commerce fields (only the `category_id` link via the existing assignment endpoint).

**Files (expected):** `dashboard/templates/manage/shopdesigner.html`, `dashboard/static/js/shop-designer.js`, `dashboard/static/css/shop-designer.css`. **Zero backend files. Zero files outside the designer surface.**

**Tests:** **new** category-UI cycle test (real Flask + isolated SQLite: create → rename → assign → filter count updates → unassign/delete → "No category" state), `test_shop_categories_api.py` unchanged-green (API untouched), designer suites green, CSRF required on every category POST/DELETE (assert 403 without token in the test). Guild scoping asserted (cross-guild id = indistinguishable 404 — existing API contract).

**Compatibility risks:** none to saved designs or purchases (data model untouched); UI risk limited to the catalog card layout (CSS-only); delete NULLs links — surfaced in copy so it is never surprising.

**Acceptance criteria:**
1. From the Designer's Product Catalog alone: create, rename, and delete a category; assign and unassign a product; every change visible immediately in the catalog and the filter (with counts).
2. Deleting a category moves its products to "No category" and they stay reachable.
3. No call to the reorder endpoint; no modification of any commerce field (asserted in test).
4. `systems/shop.html` and `cogs/*` show zero diff.

---

## 4. Test plan (cross-phase)

- **Every phase:** `bash scripts/run_js_tests.sh` + `pytest scripts/test_shop_designs_api.py scripts/test_shop_publisher.py scripts/test_shop_options.py scripts/test_shop_designer_draft_cycle.py scripts/test_shop_categories_api.py scripts/test_shop_select_dispatch.py scripts/test_shop_select_menus.py scripts/test_shop_publications.py scripts/test_shop_publication_reconcile.py` — commands and exit codes recorded in the phase report.
- Python suites reference the stored `product_select`/`option_select` kinds — they stay green **unchanged** in every phase, serving as the wire-compatibility proof.
- No live Discord publishing in tests (FakeREST/stubs only); no production data touched.

## 5. Implementation details not yet verifiable from source (flagged)

- **F1 — "Products from catalog" eligibility (D1 wording):** the verified server contract (`utils/shop_publisher.py` → `validate_action_entries`) currently requires every action entry's ROOT to be in the design's `products[]` roster (`entry_not_in_roster` / `option_outside_roster`), and Product-Select entries to be roots. Reading D1 literally as "any catalog product may be a choice" would require relaxing those validators (a behavior change outside "presentation layer only"). **Plan assumes the labels/wording exactly as locked ("Products from catalog") while eligibility stays the existing roster-backed rule; the picker lists products from the Designer's Product Catalog that belong to this design's roster.** If catalog-wide eligibility is intended, it needs its own explicit approval for the server-side relaxation. *(Decision requested: confirm assumption.)*
- **F2 — channel_id serialization precision:** `_record` returns `channel_id` as a JSON **number** (`utils/shop_publication.py:223`); `JSON.parse` loses precision for snowflakes ≥ 2^53. String comparison of `String(row.channel_id)` is safe for values < 2^53 and can under-match above it (missed confirm — the fail-safe direction is a missing extra dialog, never a wrong send). A fully precise match would require the API to serialize IDs as strings — a backend response-shape change, **out of this scope**; noted as a possible future decision.
- **F3 — test harness timer availability:** D5 directs test environments to provide timers or invoke the test path directly; the exact per-harness adjustment cannot be pre-verified and will be confirmed in the M2 report (the node harness runs with real `setTimeout`; the `hasTimers` guard exists for minimal embedders).
- **F4 — exact stale-copy inventory:** the full list of "Validate" strings is enumerable from source but per-string re-aiming will be finalized during M2 with the diff shown in its report.

## 6. Report format after each phase (fixed)

1. Exact files changed (paths + one-line role each). 2. Actual test commands + results (exit codes). 3. Compatibility findings. 4. Remaining issues or deviations. Then **stop** and wait for explicit approval.

## 7. Plan diff — v1 → v2 corrections (what this revision changed)

1. **D1 wording** updated to "Products from catalog" + "source applies to the design's Select Menus as a whole"; mixed sources explicitly excluded; eligibility ambiguity raised as F1 (v1 assumed roster wording silently).
2. **D2** expanded into the required concrete **pending** proposal (§2: exact frontend/server changes, backward compatibility, invalid/deleted/non-rostered root handling, no-migration rationale, required tests) and removed from any implicit phase.
3. **D3 location corrected:** category management moved **into the Designer's Product Catalog** (`shopdesigner.html` + `shop-designer.js` only). v1's `/shop` tab + `systems/shop.html` + `shop-publisher.js` mounting is **removed**; explicit exclusions recorded (no legacy page, no old module mount, no Discord `/shop` restore); category **reordering deferred** (v1 had it optional).
4. **D4 labels** now verbatim ("Product cards (one Discord message)" / "Shop banner (static)") + the hierarchy copy (Message → Embeds → Fields; "Fields are not product categories"; extra Embed ≠ extra message) + "No category".
5. **D5 hardened:** the v1 timer-less "Refresh preview" fallback is **deleted** — no manual button of any kind; tests adapt to provide timers (v1 N2 rejected).
6. **Publication confirm narrowed:** only `status === "published"` in the same channel (v1 said "any status"); string-only channel comparison mandated (lossy number comparisons banned) + F2 precision caveat; pending/uncertain protections explicitly preserved unchanged.
7. Phases re-cut: **M1 = D1+D4, M2 = D5, M3 = workflow+publication confirm, M4 = categories-in-designer** (v1 had categories at M4 on `/shop`); per-phase files/tests/risks/AC added; per-phase stop-and-approve cadence fixed.

---
*This plan is the only file modified in this task. No runtime code, tests, templates, CSS, or JavaScript were touched; nothing committed. Awaiting explicit approval of this revised plan (and the F1 confirmation) before starting M1.*
