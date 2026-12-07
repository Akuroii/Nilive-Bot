# Design Proposal — Draft Save vs Publish-Ready Validation (I1 closure)

**Status: APPROVED with conditions (D-A/D-B/D-C) — implemented, see `REVIEW/DRAFT_SAVE_REPORT.md`.** · 2026-12-06 · branch `arena/5915593c-nilive-bot`

## 0. Decision requested

Approve (or adjust) a split of the single design validator into two enforcement points:

- **Draft Save** — persist the design while it is being built (even with an incomplete Purchase Action / Select Menus), integrity-checked only.
- **Publish-Ready Validation** — the full commercial contract, byte-identical to today, mandatory at **Preview AND Publish**. An invalid design can never be published.

This closes I1 without hiding any failure: an unsaved state is still a visible failure, and a saved-but-incomplete draft is visibly **not publish-ready**.

## 1. Requirements mapping (your six points)

| # | Requirement | How the design satisfies it |
|---|---|---|
| 1 | Save while building, even with incomplete Purchase Action/menus | Save-time completeness blockers (`empty_roster`, `action_entry_count` min, `action_menu_count` min, `action_menu_entry_count` min) are deferred to Preview/Publish; everything else still validates at save |
| 2 | Full commercial validation mandatory at Preview and Publish; never publish invalid | Preview (`dashboard/api/shop_publisher.py:263`) and Publish (`utils/shop_publication.py:315`) keep calling `validate_design` **strict, unchanged** — the same function, same codes, same 400 |
| 3 | Current storage, **no schema migration** | `shop_designs` untouched. Readiness is **derived** by running the validator — never stored (see §5) |
| 4 | Preserve manual-save behavior; never weaken product/price validation, access, guild isolation | Only 4 completeness checks relax (§3). All product-truth checks (`unknown_product`, `invalid_product_ref`, `entry_not_in_roster`, `option_in_roster`, …) stay 400 at save. `LEVEL_OWNER`, CSRF, and cross-guild `unknown_design` 404 indistinguishability untouched |
| 5 | Never show save success before confirmed write; unsaved state must be visible | Already structural: the save route commits, then **re-reads the row** (`_fetch_design` after `db.commit()`, `shop_designs.py:304–328`) and returns the read-back record — success is shown only from that. Unsaved states stay visible: red badge + `#sd-dirty` + readiness item (§6) |
| 6 | Real Flask + SQLite tests; full cycle: incomplete save → reload → complete → preview → publish | New harness `scripts/test_shop_designer_draft_cycle.py`, exactly that cycle plus negative cases (§7) — no auto-success mocks |

## 2. Current state (code facts)

One validator, `utils/shop_publisher.py:927 validate_design()` (Step 0 contract), is called from **three** places with identical strictness:

| Call site | Route | Today | After (proposal) |
|---|---|---|---|
| `dashboard/api/shop_designs.py:302` | `POST /api/shop-publisher/designs` | any completeness gap → **400**, nothing saved | integrity gaps → 400; completeness gaps → **200 + `draft_problems`** |
| `dashboard/api/shop_publisher.py:263` | `POST /api/shop-publisher/preview` | gap → 400 `problems` | **byte-identical** |
| `utils/shop_publication.py:315` | publish flow (before any Discord call) | gap → refusal | **byte-identical** |

Problem-code inventory, classified (min = minimum-side of a count check; max = Discord/DB hard maximum):

| Code | Check | Class | Proposal |
|---|---|---|---|
| `invalid_name`, `invalid_source_template`, `invalid_id`, envelope shapes | request integrity | **Save blocker** | unchanged |
| `invalid_product_ref`, `unknown_product`, `duplicate_product`, `option_in_roster` (roster); `invalid_product_ref`, `unknown_product`, `duplicate_entry`, `entry_not_in_roster`, `option_outside_roster`, `option_in_product_select`, `orphan_option`, `option_chain`, `option_select_multi_family` (entries) | product truth / commerce integrity | **Save blocker** | **unchanged 400** (req. 4) |
| `unknown_action_kind`, `action_menus_not_allowed`, `unexpected_menu_index`, `invalid_menu_index`, `invalid_action_menu`, `invalid_action_menu_placeholder`, `action_menu_placeholder_limit`, `action.entries` not a list | structural integrity | **Save blocker** | unchanged 400 |
| `action_entry_count` **max** (>25), `action_menu_count` **max** (>5), `action_menu_entry_count` **max** (>25) | hard Discord limits | **Save blocker** | unchanged 400 |
| `empty_roster` (products[] empty), `action_entry_count` **min** (0 entries), `action_menu_count` **min** (0 menus in a menus layout), `action_menu_entry_count` **min** (a menu with 0 choices) | **completeness** — fixable by continuing to build | **Draft-tolerated** | 200 at save, listed in `draft_problems`; still 400 at Preview/Publish |

## 3. Draft Save vs Publish-Ready — the exact difference

| | **Draft Save** (`POST …/designs`) | **Publish-Ready** (Preview + Publish) |
|---|---|---|
| Purpose | Faithful persistence of the work-in-progress | The commercial gate that protects what members see |
| Envelope/name/source | ✅ required | — (already stored) |
| Product truth (products exist, roots only, entries in roster, option rules) | ✅ enforced | ✅ enforced (same codes) |
| Structural integrity (kinds, menu_index bounds, placeholder types/limits) | ✅ enforced | ✅ enforced |
| Hard maxima (≤25 entries, ≤5 menus, ≤25/menu) | ✅ enforced | ✅ enforced |
| **Completeness** (≥1 roster product, ≥1 entry, each menu ≥1 choice) | ❌ tolerated → `draft_problems` | ✅ **enforced → 400/refusal with the same codes as today** |
| Success signal | `{"success": true, "design": <read-back record>, "draft_problems": [...]}` | unchanged responses |
| Failure signal | 400 `problems` (integrity) — or network/5xx → client badge | unchanged 400 `problems` |

A `draft_problems` entry is the **same** `{code, path, message}` shape as `problems`, so the readiness checklist can render both uniformly. Nothing is ever hidden: if `draft_problems` is non-empty, the design is visibly "not publish-ready" and Publish is refused **server-side regardless of any client state**.

## 4. API contract impact (old → new)

| Endpoint | Change | Detail |
|---|---|---|
| `POST /api/shop-publisher/designs` | **additive + 1 behavioral delta** | New optional response key `draft_problems` (also on update). The 4 min-side completeness codes stop returning 400. Everything else identical (full-overwrite semantics, read-back record, `unknown_design` 404s, permission/CSRF) |
| `GET /api/shop-publisher/designs` | additive (optional) | Each record may carry derived `draft_problems` so the UI can mark saved drafts as not-publish-ready. Derived at read; never stored |
| `DELETE …/designs/<id>` | none | |
| `POST …/preview` | **none** | strict gate kept |
| `POST …/publications/publish` (and update/recheck/…) | **none** | strict gate kept before any Discord call |
| `shop_designs` schema / `design_json` shape | **none** | no column, no key added to the snapshot (§5) |

Existing tests that change (to the new intended behavior, after approval — no assertions deleted, they move):

| Test (`scripts/test_shop_designs_api.py`) | Today | After |
|---|---|---|
| `test_save_reuses_the_design_problem_codes` — `empty_roster` case | 400 at save | 200 + `draft_problems` (subject to decision D-A below); the other 3 cases stay 400 |
| `test_select_menu_counts_follow_discord_limits…` — `empty_menu` case | 400 `action_menu_entry_count` | 200 + `draft_problems`; `six_menus` (max) stays 400 |
| `test_two_select_menus_reject_missing_or_out_of_range_menu_indexes` | 400 with both codes | still 400 (stays blocked by `invalid_menu_index`); `action_menu_entry_count` moves to `draft_problems` in the response |
| `test_shop_publisher.py` validator unit tests (139) | — | **unchanged** (strict mode remains the default of `validate_design`) |
| JS harnesses | — | `test_shop_designer_live_ux.js` keeps its real-failure case; a new case asserts incomplete-draft auto-save **succeeds** with a visible not-publish-ready state |

## 5. Why no schema migration (and rejected alternatives)

The design's readiness is a **function of (design_json, live catalog)** — products can be deleted or re-priced after any save, so a stored status column would go stale anyway (the existing "stale product reference surfaces at preview" rule, `shop_designs.py` docstring). Deriving readiness by running the already-shared validator is always correct and costs nothing.

- ✅ **Chosen: derived readiness.** `validate_design(..., incomplete_ok=True)` at the save call site only: returns `(problems, draft_problems)`; strict call sites and all existing validator tests keep the current single-list signature/behavior.
- ❌ `status`/`draft` column — schema migration (forbidden now) and stale truth.
- ❌ Flag inside `design_json` (`{"draft": true}`) — pollutes the locked orchestration snapshot ("persist config only, ignore unknown keys") and drifts from reality the moment the catalog changes.

## 6. Frontend behavior (Shop Designer)

- **Auto-save** (unchanged mechanics: debounce, name auto-fill, read-back-gated success): on a 200 with `draft_problems`, the badge shows a **neutral** state, e.g. `Auto-saved (draft — not publish-ready)`; on `draft_problems: []` it keeps `Auto-saved ✓`. True failures keep the red `Auto-save failed: …` badge and the `#sd-dirty` mark (req. 5 — nothing hidden).
- **Manual Save**: identical flow and strings (`Design saved.`, `Enter a design name before saving.`, `Saved the submitted snapshot; newer edits remain unsaved.`). The only delta: a formerly-400 incomplete draft now saves — the button never lied before and doesn't now.
- **Publish readiness checklist** (Phase A A3): one new item — `Design is complete enough to publish` ✗/✓ with the `draft_problems` messages as the reason (plain-language, same style as the other items). Publish button gating logic itself stays as Phase A defined it (server refuses anyway — belt and suspenders).
- **Live Preview**: unchanged — incomplete drafts never render (client pre-check + strict preview endpoint, per req. 2).

## 7. Test plan (real Flask + SQLite, per req. 6)

New `scripts/test_shop_designer_draft_cycle.py` (pytest, `phase1_support` scratch DB, real routes; Discord stubbed ONLY at the `DiscordREST` boundary like T1):

1. **Save incomplete** (roster but no action entries; and menus-with-empty-choice variant) → 200, `draft_problems` contains `action_entry_count`/`action_menu_entry_count`, row persisted.
2. **Reload** via `GET /api/shop-publisher/designs` → identical config, `draft_problems` still listed.
3. **Complete** the draft (entries + choices) → 200, `draft_problems: []`.
4. **Preview** → 200 full render (action custom_ids built).
5. **Publish** → 201 (DiscordREST stubbed), then the strict gate re-verified.
6. **Negative — cannot publish invalid**: re-save an incomplete version → publish attempt → refused with the same problem codes, no Discord call made.
7. **Negative — truth checks never weakened**: `unknown_product` / `entry_not_in_roster` at save → 400 (both in draft mode).
8. **Unchanged protections**: cross-guild id → 404 `unknown_design`; non-owner → 403; CSRF missing → 403.

Plus: the updated `test_shop_designs_api.py` rows (§4), one new live-UX JS case (§4), and the full existing matrix stays green.

## 8. Risks

- Callers that relied on save-400 as a "completeness alarm" (today: the Studio's red badge) must read `draft_problems` instead — mitigated by §6 (the badge/ checklist state is still explicit).
- `action_menu_count` min-side: a `menus: []` layout will now save as a draft; the strict gates still require 1–5 menus at preview/publish.
- Rollback = revert the save-call-site switch; no data to migrate back.

## 9. Approval checklist (decisions)

- **D-A**: include `empty_roster` in draft tolerance (recommended: YES — a presentation-only sketch is a legitimate draft; auto-save already refuses zero-content drafts via `hasMeaningfulDraft`, so name-only junk cannot appear unattended). NO = empty drafts stay 400 at save.
- **D-B**: include derived `draft_problems` on `GET` records (recommended: YES — needed for the readiness item; additive key).
- **D-C**: approve the §4 contract delta and the corresponding test-assertion updates as the new intended behavior.

Nothing is implemented until you approve. Phase B stays blocked.
