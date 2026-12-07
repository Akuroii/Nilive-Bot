# Shop Designer — UX Audit & Redesign Proposal (READ-ONLY)

**Branch:** `arena/5915593c-nilive-bot` · **HEAD verified:** `4881e0f` (clean, 0 modified files) · **Date:** 2026-12-06
**Method:** static code reading only (no tests executed, no files modified, preview environment untouched).
Statements are marked **(verified)** when traced to code and **(assumption)** when inferred.

---

## 1. Select Menu architecture — critical

### 1.1 Current behavior (verified)

**Wire level** — `utils/shop_publication.py` → `action_components()` (line 374):
- `kind == "buttons"` → Action Rows of Button components (`type: 2`, style 3 = green), `custom_id = shop_buy_<row_id>`, up to 5 per row.
- **Both** `product_select` and `option_select` → String Select components (`type: 3`, `min_values: 1, max_values: 1`), one Select per Action Row.
  - Single/legacy menu: `custom_id = shop_buy_sel_<context_id>` (context = design id).
  - Multi-menu layout: `custom_id = shop_buy_sel_<context_id>_<menu_index>` per menu.
  - **Every option's `value` is `shop_buy_<row_id>` in every menu** — the purchase handle.

**Answers to the six questions:**

1. **Are Product Select and Option Select the same Discord component?** — **YES (verified).** Identical String Select on the wire; `action_components()` treats every non-button kind through the same `select_component()` path. The only wire-level variance (`shop_buy_sel_<ctx>` vs `shop_buy_sel_<ctx>_<menu>`) applies equally to both kinds and depends only on the multi-menu layout, not the kind.
2. **What changes between them?** — Designer-side and validation-side only (verified):
   - **Choice source**: `product_select` entries must be ROOT products (`option_in_product_select` rejects option rows — `validate_action_entries`, `utils/shop_publisher.py`). `option_select` entries must be DIRECT options of exactly ONE root family (`root_in_option_select`, `option_select_multi_family`).
   - **Default label**: `{{product.name}}` vs `{{product.name}} — {{product.price}} {{product.currency}}` (`DEFAULT_ENTRY_LABELS`).
   - **UI**: Option Select shows a "Root product" selector and loads `/api/shop-publisher/products/<root>/options` (`loadOptionFamily`, `shop-designer.js`); Product Select lists rostered roots.
   - Switching kind **to or from** `option_select` clears all entries (kind-change handler, `shop-designer.js`).
3. **Is the root chosen by the designer while the member sees only child options?** — **YES (verified).** The root is chosen in config (`#sd-action-option-root`, must be a rostered root); entries reference option rows only; the root itself is rejected as a choice (`root_in_option_select`); the published menu lists exactly those options. The root is **not stored** in the saved design — it is re-inferred from entries' `option_of_id` (`inferOptionRoot`, `shop-designer.js`).
4. **Does the runtime purchase handler distinguish the action kinds?** — **NO (verified).** `cogs/shop.py` `on_interaction` (line 2007): `custom_id` starting `shop_buy_sel_` → take `values[0]`, strip `shop_buy_`, call `process_purchase(item_id)`; `custom_id` starting `shop_buy_` (button) → same `process_purchase(item_id)`. `_process_purchase` loads the `shop_items` row by id and runs the ONE existing purchase engine. Kind is invisible at purchase time.
5. **Can multiple Select Menus use different choice sources?** — **NO (verified).** `draft.action.kind` is global per design; Option Select enforces ONE root family across ALL entries (all menus) via `option_select_multi_family` (server) and `optionRootId` (client). Menus only partition the same entry pool (`menu_index`).
6. **Limitations / confusing behaviors:**
   - The names imply two different Discord components; they are one. The real variable is the **choice source**.
   - Option Select locks the whole design to one product family — a second product's options cannot appear anywhere.
   - Kind-switching rules are asymmetric (buttons↔product_select keep entries; option_select clears) and easy to hit accidentally.
   - Dual persisted schema: legacy single menu (`action.placeholder`) vs `action.menus[]` with per-entry `menu_index` — both must stay loadable (`restoreSavedDesign`).
   - The server contract lets **buttons** reference option rows (`buttons entries may reference a root or a purchase-option row`), but the designer's picker never offers them — an intentional-looking but invisible asymmetry.
   - Multi-menu entry badges ("Select Menu 2 · Choice 3") and per-entry menu re-assignment selects are correct but dense.

### 1.2 User-facing explanation (plain language)

- **Buttons** — one green button per product under the message; each click buys that product.
- **Product Select** — one (or up to five) dropdown menus whose choices are whole products from your roster; the member picks one and buys it.
- **Option Select** — one dropdown (or up to five) whose choices are the variants of ONE chosen product (e.g. colors of a dye); the member picks a variant and buys that variant. The parent product itself is never a choice.

### 1.3 UX problems — genuine flaws vs intentional

| # | Issue | Verdict |
|---|-------|---------|
| U1 | "Product Select / Option Select" naming suggests component differences that do not exist | **Genuine design flaw** (naming/mental model) |
| U2 | One root family per design in Option Select | **Intentional constraint** (`option_select_multi_family`) but undisclosed in the UI copy — becomes a flaw when a user expects two dropdowns of two products |
| U3 | Invisible buttons/option-row asymmetry | Intentional (compat) but confusing |
| U4 | Root re-inferred, not stored (empty option list = lost root) | **Genuine gap** (data model) |
| U5 | Kind switch silently clears entries | Intentional (ids are family-specific) but needs a warning |

### 1.4 Evaluation of the proposed UX ("One concept: Select Menu")

**Verdict: correct direction — adopt with one amendment.** The proposal (one "Select Menu" concept with two choice sources: products of the roster / options of one root product) maps 1:1 onto the real degrees of freedom and the existing schema. It is not a new system; it is a re-presentation of `product_select`/`option_select` as one kind + a source switch.

**Recommended model:**

- **Action kind: "Buttons" | "Select Menu"** (two kinds, not three).
- **Select Menu → "Choice source": `Products from this design's roster` | `Options of one product`** (per DESIGN, matching today's global-kind + single-family reality).
- Multi-menu layout stays as an **advanced disclosure**: "Add another menu (up to 5)" — never the headline concept.
- Per-menu mixed sources: **reject for now** (would require schema change, new server invariants, and re-think of purchase semantics; Discord gains nothing — each menu still buys `shop_buy_<id>`).
- The configuration panel must always show **"What members will see"** wording: e.g. under Options source: *"Members will see N options of <root name>; the product itself is not a choice."*

### 1.5 Compatibility risks (this section)

- Saved designs store `kind: "buttons"|"product_select"|"option_select"` — a rename needs a read-time mapping (store nothing new for V1: `product_select`→Menu/Products, `option_select`→Menu/Options).
- `menus[]`/`menu_index`/legacy `placeholder` must remain loadable and re-savable in the same wire shape.
- **custom_id family `shop_buy_*` / `shop_buy_sel_*` must not change** — `cogs/shop.py` dispatch depends on it.

---

## 2. Presentation modes

### 2.1 Exact current output (verified — `preview_design`, `utils/shop_publisher.py`)

| Case | `per_product` | `frame` |
|---|---|---|
| 1 roster product | Whole message (content + embeds) resolved with that product's tokens | Resolved once, **no** product context |
| N>1 roster products | **Embed fan-out**: each product × each template embed → all cards concatenated into ONE message's `embeds[]` (product-major order). Shared **content** resolves with **no** product context (product tokens stay verbatim + `unresolved_product_token` warnings) | Resolved once; product tokens anywhere stay verbatim + reported |
| Multiple embeds | Same as above: >10 rendered embeds → `presentation_limit` warning = **publish blocker** (`BLOCKING_PREVIEW_CODES`) | Template embeds as typed (≤10 by embed schema) |
| Tokens in content vs embeds | Content gets product context ONLY when the roster has exactly 1 product. `{{product.emoji}}` is supported only in content / embed descriptions / embed field values | No token resolves against a product |

**Multiple messages never happen** — one publication = one Discord message (`message_payload` → `create_message`). The fan-out is multi-**embed**, not multi-message.

### 2.2 User-facing explanation

- **Per product** — "Repeats the embeds once per product, all inside one Discord message. Product tokens like `{{name}}` work inside the embeds; in the shared message text they work only if the design has exactly one product."
- **Frame** — "One fixed banner message; products appear only in the purchase buttons/menus. Product tokens do not fill here."

### 2.3 UX problems

- **Genuine flaw:** "Per product" / "Frame" names do not convey fan-out vs banner, nor the content-token trap (multi-product + `{{name}}` in content → literal `{{name}}` posted). The preview warns, but only after the fact.
- Intentional: single-message identity ("preview == publish") is a locked design property — keep.

### 2.4 Recommended naming (behavior unchanged)

- `per_product` → **"Product cards (one message)"** — hint: "Embeds repeat per product in one message; message text is shared."
- `frame` → **"Shop banner (fixed)"** — hint: "One static message; products live in the purchase action."
- Add inline (non-blocking) hint when content holds product tokens and roster > 1: *"Product tokens in the message text cannot resolve for multiple products."* (server already reports it — mirror it at edit time).

---

## 3. Embed editor

### 3.1 Current behavior (verified)

- The designer reuses the Embed Builder V2 stack (`embed/model|store|validate|preview|views/rail|views/inspector` — loaded via `data-page-script`).
- **Rail** (`embed/views/rail.js`): a tree — **Message content node → Embed nodes → Field nodes**. "Add Embed" lives on the message root (disabled at `embeds_max`); each embed carries its own **add-field** control; keyboard ↑/→/← navigate the hierarchy.
- **Inspector** (`embed/views/inspector.js`): direct property editor for the selected node — three panels: `content` (message content), `embed`, `field`.
- In the Shop Designer these are split across columns: rail inside "Presentation" (left column), inspector as "Presentation properties" in the far-right column (verified in `shopdesigner.html`).
- Message content vs embed content: modeled correctly as separate nodes; token catalog documents where tokens may appear.

### 3.2 UX assessment

- **Parent-child IS modeled clearly in the rail** (tree + inline add buttons). The genuine flaw is **spatial**: editing an embed's properties happens ~2 screens away in the right column, and the "Context inspector" (top right) is a THIRD panel that is not the embed inspector — two inspectors stacked in one sidebar.
- **Recommendation (no functionality replaced):** keep rail + inspector; (a) rename the right column sections to "Selected: Message / Embed / Field" reflecting the active node, (b) when a node is selected in the rail, flash/scroll its inspector panel into view, (c) collapse "Context inspector" into the same sidebar as a lower section (it duplicates product/action metadata already shown inline).

---

## 4. Validation and preview duplication

### 4.1 Trigger inventory (verified — `shop-designer.js`)

- `invalidatePreview()` is called by **every edit**: action add/remove/reorder, kind change, root change, menu add/remove/reorder/placeholder input, entry label/description/emoji input, menu reassignment, roster add/remove/reorder, presentation sync (any embed edit), template load, design load/reset, emoji prepare/reconcile.
- It clears the preview, marks dirty, and schedules **`scheduleAutoPreview()`** → `validateActionDraft()` after **400 ms** debounce (`data-auto-preview-ms`).
- **`validateActionDraft()`** is ALSO the click handler of the **"Validate action"** button. It does client pre-checks, then POSTs `/api/shop-publisher/preview` — the SAME server pipeline the publish path reuses.
- **Why the same operation runs more than once:** (a) manual click while a debounced run is pending → two POSTs (the second sequence wins; the first response is dropped); (b) rapid edits across two panels each reset the timer (fine) but interleaved manual clicks are un-debounced. **Stale results are prevented** (`actionValidationSequence`, `saveRequestSequence`, `listGeneration`, `designListRequestSequence` guards — verified), but **redundant requests do occur**.
- Another duplicate: `post_publish`/`update_publication` run `prepare_design()` **twice** (pre-ack + fresh) — intentional TOCTOU hardening in `utils/shop_publication.py`, not a defect.

### 4.2 Concept fragmentation (verified)

Five "validation" surfaces compete: (1) `#sd-validation` (embed limit issues), (2) `#sd-action-validation`, (3) `#sd-preview-status` + (4) preview warnings panel (server), (5) publish readiness checklist + `draft_problems` badges. Plus auto-save badges. Status copy is inconsistent: many messages still say *"Validate action to refresh the preview"* although the preview auto-refreshes (leftover manual-era copy), while the template hint says the preview "refreshes automatically".

### 4.3 Recommendations (server validation untouched)

- **Keep ONE pipeline** (already true server-side). UI: unify (1)–(4) into a single **"Design check"** panel with one status chip: `Editing → Checking… → Ready · N warnings → Not ready: …`.
- **Keep the manual button, relabel "Check now"** (it is the explicit re-run affordance and covers timer-disabled embedders); auto-preview remains the default driver. Removing it is possible but saves little and removes user control.
- Rewrite all stale "Validate action to refresh…" strings to "Updating preview…" since the debounce already runs.
- Publish readiness (5) stays a separate concept on purpose (it concerns the SAVED snapshot, not the live draft) — but label it explicitly: *"Checked against the saved design"*.

---

## 5. Publication duplication

### 5.1 Lifecycle (verified — `utils/shop_publication.py` + `dashboard/api/shop_publications.py` + `shop-publications.js`)

One publication row ↔ one Discord message. `post_publish`: `create_pending` → `DiscordREST.create_message(payload)` → `published` + `message_id`. States: `pending / published / failed / updating / replacement_sending / replacement_send_uncertain / replacement_retry_authorized / unpublishing / attention`.

| Case | Verdict |
|---|---|
| Multiple embeds in one design | **Expected — ONE message** (`message_payload`; fan-out stays inside one `embeds[]`). Never multi-message. |
| Multiple publications per design (e.g., several channels) | **Expected** — each Publish creates one row + one message; deleting a Design is blocked while any exists (`design_has_publications` 409). |
| Repeated clicks / double Publish | Client-guarded (`publishInFlight`, button disabled) — verified. Server has **no (design,channel) uniqueness** — two tabs or two deliberate publishes to the same channel produce two messages. UI warns "sending again can duplicate the message" **only** for pending/uncertain contexts (`uncertainPublishContexts`), not for an already-published pair. Minor **genuine gap**: a same-channel re-publish deserves an explicit "This will post a second message" confirmation. |
| Retry after uncertain send | **Correctly refused**: 202 "Do not retry" + record pending attention; Update/Unpublish withheld; recovery paths are `authorize-replacement` (explicit) and `forget` (DB-only, typed confirmation, Discord untouched). Keep exactly as is. |
| Repeated publication entries in the dashboard | List mirrors DB rows 1:1 — duplicates in the list mean real duplicate messages. Expected. |

### 5.2 Minor UX notes (do not touch safety)

- Channel picker + numeric Channel ID input duplicate one value (picker fills the input — intentional).
- "Re-check with Discord" only clears confirmed-missing records — correct; its label could say "Remove records of messages Discord confirms gone".

---

## 6. Product addition and workflow

### 6.1 Current behavior (verified)

- Catalog "Add" inserts into the roster, flips the button to "Added", **moves focus to the next Add button** (batch-friendly), leaves the user in the catalog (which lives in a bottom `details` panel below the studio grid). No navigation, no step model. Roster reorder/remove stay inline.
- After adding, the user must scroll up to Presentation/Purchase action manually.

### 6.2 Evaluation of the guided 5-stage flow

The proposed stages (Products → Presentation → Purchase Action → Preview → Publish) map exactly onto the existing panels and the natural build order. **Adopt as a stage rail with non-forced navigation:**

- A slim persistent **stage rail** (top of workspace): `1 Products · 2 Presentation · 3 Purchase action · 4 Preview · 5 Publish` — each stage scrolls/focuses its panel; completed stages get a checkmark (e.g. roster non-empty = ✓, presentation valid = ✓, action valid = ✓).
- **Add keeps adding** (no navigation per product — the requirement). After the first add, show a quiet inline affordance: *"3 products added → Continue to Presentation"* (button appears next to the roster count, never auto-navigates).
- Stage order is advisory only; every stage stays reachable at any time.

---

## 7. Uncategorized and Shop Categories

### 7.1 Trace results (verified)

- **Database:** `shop_categories` (name, emoji, enabled, sort_order) + `shop_items.category_id` link (migration adds the column) — `database.py`.
- **API:** `dashboard/api/shop_categories.py` — complete CRUD + assign: `GET/POST /shop-publisher/categories`, `DELETE /shop-publisher/categories/<id>` (NULLs links), `POST /shop-publisher/categories/reorder`, `POST /shop-publisher/products/category` (assign/unassign). LEVEL_OWNER.
- **Management UI:** **built but orphaned.** `dashboard/static/js/shop-publisher.js` registers `NERO.definePage('shop-publisher', …)` mounting `#sp-category` category manager + product category assignment selects — **no template hosts it** (grep: `data-page-module="shop-publisher"` and `id="sp-` appear in NO template). The API docstring itself lists "picker/UI integration (Slice 2)" as a later slice that never shipped.
- **Product admin today:** `/shop` → `systems/shop.html` ("Add Shop Item" form, Items/Purchases/Temp Roles tabs) with `item-type` (product **Type**), price, role, etc. — **zero category references** (`grep -c categor` = 0). Product CRUD = `dashboard/api/economy_shop.py` (`/api/shop/item`).
- **"Uncategorized" in the Designer** (`renderCategoryFilter`, `shop-designer.js`): counts products whose `category_id` is NULL **or** points at a category missing from the loaded list (`productCategoryKey` collapses both to `'none'`). Because deleting a category NULLs links, stale references are rare; the practical cause is simply that **no reachable UI can assign a category**, so everything lands in Uncategorized.
- **Product Type vs Shop Category:** distinct concepts. `type` = commerce behavior (role, temp_role, xp_boost, prestige, potion, title, custom…) shown as a meta chip; `category` = presentation grouping (name+emoji+order) used only by the Designer filter. Stale comment in `shop_publisher.py` ("transitional grouping until the Category model lands") predates the shipped category model.

### 7.2 Recommendation

**Expose a real Category Manager — do NOT remove the Designer filter, and do NOT invent anything new.** The backend and even the UI module already exist. Trade-offs:

| Option | Pros | Cons |
|---|---|---|
| **(A) Mount the existing orphaned module** (Category manager + assignment) on a real surface — recommended, e.g. a "Categories" section in the Designer's Products panel or its own manage page | Near-zero new logic; backend already tested; unblocks the Designer filter | Needs a template host + lifecycle wiring |
| (B) Minimal category controls inside `/shop` item form | Lives next to product editing | Older inline-JS stack; duplicates the orphaned module |
| (C) Temporarily hide the Designer filter | Instantly removes confusion | Throws away working backend; hides the real model; must be re-done later |

Interim copy fix (any option): rename the filter option "Uncategorized" → **"No category"** and the per-product chip "Category: Uncategorized" → **"Category: —"**.

---

## Consolidated recommended design (one coherent workflow)

**Left rail:** Designs + Token catalog *(unchanged)*
**Stage rail (new):** 1 Products · 2 Presentation · 3 Purchase action · 4 Preview · 5 Publish *(advisory, non-forced)*

**Stage panels (labels proposed):**
1. **Products** — "Catalog" (filter: *Category*), "Product roster (order)" · Add stays in place; "Continue to Presentation" affordance after first add · Category manager section (Option A).
2. **Presentation** — Mode: *"Product cards (one message)" / "Shop banner (fixed)"* + one-line hints · Embed tree (rail) + properties inspector beside it · Message text shown as the tree's first node ("Message text (shared)").
3. **Purchase action** — Kind: **"Buttons" | "Select Menu"** · Select Menu → **"Choice source": Products of this roster | Options of one product** · Advanced disclosure: "Menus (up to 5)" · Always-visible member preview line ("Members will see …").
4. **Preview** — the existing live preview + merged **Design check** panel (single status chip + problems list + resolved tokens).
5. **Publish** — saved-design selector, channel picker, **Readiness checklist (saved design)**, publication list (unchanged safety flow).

---

## Compatibility risks (global)

1. **Saved designs** (`shop_designs.design_json`): kind strings, `menus[]`/`placeholder` dual schema, `menu_index`, entry fields — read-time mapping only; no schema change required. (Optional additive field `action.option_root_id` would fix inference gap U4 — decision below.)
2. **Runtime purchase handling**: `shop_buy_*` / `shop_buy_sel_*` custom_ids and `values` semantics are frozen — `cogs/shop.py` must not change.
3. **Publication safety**: state machine, uncertain/replacement/forget flows, double `prepare_design`, warning-ack fingerprinting — untouched by this proposal.
4. **Server validation codes** (`option_in_roster`, `option_select_multi_family`, …) remain the single source of truth; any UI merge must keep producing the same stored wire shapes.

## Acceptance criteria (post-implementation scenarios)

1. **Select Menu merge:** A design saved with `kind: product_select` loads as "Select Menu / Products source" and republishes byte-identical components (FakeREST payload compare); `option_select` loads as "Options of one product" with root auto-selected; changing source with existing entries asks for confirmation before clearing.
2. **Member view clarity:** With Options source the panel shows "Members will see N options of X; X is not a choice"; FakeREST send shows exactly those options.
3. **Modes:** 3-product roster + 2-embed template in "Product cards" renders 6 embeds in ONE preview message and the publish gate blocks at >10 with the existing `presentation_limit`; "Shop banner" shows product tokens unresolved with the new inline hint.
4. **Validation:** Typing 10 chars in a label field produces exactly ONE `/preview` request per pause window; "Check now" and auto-preview write into ONE Design check panel; no message says "Validate action to refresh" anymore.
5. **Publication:** Double-clicking Publish sends exactly one FakeREST create_message; re-publishing the same design+channel raises "This will post a second message" confirmation; uncertain send offers no retry and forget requires typed confirmation (unchanged).
6. **Categories:** Create category → assign 2 products → Designer filter shows "Name (2)" and chips update; delete category → both return to "No category".
7. **Workflow:** Adding 3 products consecutively never navigates away; "Continue to Presentation" appears after the first add and is never automatic; stages jump both directions.

## Decision requests (owner input required)

- **D1 — Select Menu model:** Approve "Buttons | Select Menu + per-design Choice source" (mixed-source menus rejected for now)? *(Recommended: approve.)*
- **D2 — Persist `option_root_id`:** additive JSON field so Option Select keeps its root even when entries are emptied? *(Recommended: yes — backward compatible.)*
- **D3 — Category Manager surface:** Option A (mount existing orphaned module) vs B (inside `/shop` form) vs C (hide filter)? *(Recommended: A.)*
- **D4 — Copy approval:** mode names ("Product cards (one message)" / "Shop banner (fixed)"), "No category", unified "Design check" panel labels.
- **D5 — Validate button:** keep as "Check now" (recommended) or remove entirely in favor of auto-preview?

*End of audit. No files were modified; awaiting explicit approval before any implementation.*
