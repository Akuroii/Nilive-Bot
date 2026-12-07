# Shop Designer UX — M3 Delivery Report
**Phase:** M3 — Workflow UX + Duplicate Publication Confirmation
**Branch:** `arena/5915593c-nilive-bot` (HEAD `4881e0f` — "Draft Save"). All of M1+M2+M3 are **uncommitted working-tree changes**; no commit/PR/merge/deploy was made (per standing bindings).
**Date:** 2026-12-06

---

## 1. Exact changed-file list (`git status --short`)

```
 M dashboard/static/css/shop-designer.css
 M dashboard/static/js/shop-designer.js
 M dashboard/static/js/shop-publications.js
 M dashboard/templates/manage/shopdesigner.html
 M scripts/test_shop_designer_actions.js
 M scripts/test_shop_designer_button_emoji.js
 M scripts/test_shop_designer_catalog.js
 M scripts/test_shop_designer_live_ux.js
 M scripts/test_shop_designer_persistence.js
 M scripts/test_shop_designer_presentation.js
 M scripts/test_shop_designer_preview.js
 M scripts/test_shop_designer_preview_save_publications.js
 M scripts/test_shop_designer_select_menus.js
 M scripts/test_shop_publications.py
 M utils/shop_publication.py
?? REVIEW/SHOP_DESIGNER_M1_REPORT.md
?? REVIEW/SHOP_DESIGNER_M2_DIFF.patch
?? REVIEW/SHOP_DESIGNER_M2_REPORT.md
?? REVIEW/SHOP_DESIGNER_UX_AUDIT.md
?? REVIEW/SHOP_DESIGNER_UX_IMPLEMENTATION_PLAN.md
?? scripts/test_shop_m3_workflow_publish.js
```

The nine `test_shop_designer_*.js` files carry the **M1+M2** test work (approved in those phases) that has never been committed. **M3 itself changed 7 files** (marked ◆ below):

| File | Change summary |
|---|---|
| ◆ `utils/shop_publication.py` | `_record()` now emits `channel_id_text` = `str(int(channel_id))`, generated in Python **before JSON serialization** (exact decimal). Numeric `channel_id` kept **unchanged** for compatibility. No schema change; no lifecycle change. |
| ◆ `dashboard/templates/manage/shopdesigner.html` | (a) Workflow block after the roster: "Workflow: Products → Presentation → Purchase Action → Preview → Publish…" line + `#sd-continue-presentation` button (hidden until the roster has products). (b) Publish-stage copy distinguishing **multiple Embeds inside ONE Discord message** from **publishing again = ANOTHER SEPARATE Discord message**. (c) `id="sd-publications"` on the publish section (workflow anchor). |
| ◆ `dashboard/static/js/shop-designer.js` | `#sd-continue-presentation` ref; `renderRoster()` shows it only when products exist; click sets `data-workflow-stage='presentation'`, guarded `scrollIntoView` into the Presentation section, status line "Continue with Presentation — build the message members will see." **No navigation is ever forced** after product additions; navigation never touches the draft (autosave/persistence untouched). |
| ◆ `dashboard/static/js/shop-publications.js` | `loadedPublications` store; `publicationChannelKey()` (exact `channel_id_text`, legacy numeric key fallback); `publicationChannelExactMatch()` (exact-only, used by the new confirmation); `pendingChannelLocked()` (safety-lock lookup, identical strength to pre-M3); **duplicate-published confirmation** placed BEFORE the preserved pending/uncertain confirmation; all publish-time channel matching is exact-string — the lossy `String(Number(...))` rounding hack is gone from channel matching. |
| ◆ `dashboard/static/css/shop-designer.css` | `.sd-workflow-continue` styling only. |
| ◆ `scripts/test_shop_publications.py` | New regression `test_channel_id_text_is_exact_for_large_snowflakes` (see §3). |
| ◆ `scripts/test_shop_m3_workflow_publish.js` | New 31-check JS harness covering the 10 required scenarios (see §3). |

`git diff --stat HEAD` (full uncommitted delta since HEAD — M1+M2+M3):

```
 dashboard/static/css/shop-designer.css             |  11 ++
 dashboard/static/js/shop-designer.js              | 170 +++++++++++++++------
 dashboard/static/js/shop-publications.js          |  69 +++++++-
 dashboard/templates/manage/shopdesigner.html      |  37 +++--
 scripts/test_shop_designer_actions.js              |  33 ++--
 scripts/test_shop_designer_button_emoji.js         |  11 +-
 scripts/test_shop_designer_catalog.js              |  15 +-
 scripts/test_shop_designer_live_ux.js              |  20 ++-
 scripts/test_shop_designer_persistence.js          |  14 +-
 scripts/test_shop_designer_presentation.js         |   6 +
 scripts/test_shop_designer_preview.js              |  22 +--
 ...test_shop_designer_preview_save_publications.js |  15 +-
 scripts/test_shop_designer_select_menus.js         |  10 +-
 scripts/test_shop_publications.py                  |  23 +++
 utils/shop_publication.py                          |   7 +-
 15 files changed, 353 insertions(+), 110 deletions(-)
```

## 2. Diff integrity

- `git diff --check HEAD` → **exit 0** (no whitespace errors).
- Complete diff saved to **`REVIEW/SHOP_DESIGNER_M3_DIFF.patch`** (1051 lines: tracked `git diff HEAD` + the new untracked test file appended via `git diff --no-index`). It spans all uncommitted work since HEAD (M1+M2+M3), per the note in §1.

## 3. Tests — commands, results, exit codes

**New M3 JS harness** (10 required scenarios → 31 checks):
```
$ node scripts/test_shop_m3_workflow_publish.js
▶ A. Non-forced workflow: stages, continue action, draft integrity   … 13 checks
▶ B. Duplicate-published confirmation (exact channel, exact design, published only) … 6 checks
▶ B2. Other channels are unaffected; embeds are never publication rows … 3 checks
▶ B3. Double-click Publish cannot submit twice … 1 check
▶ D. Pending/uncertain protections are preserved exactly … 5 checks
▶ D2. Legacy rows (no channel_id_text): safety guards stay, confirm stays exact-only … 3 checks
31/31 checks passed.   → exit 0
```
Scenario map (requirement → checks):
1. **5-stage navigation** → A: "stage 1 Products … stage 5 Publish is present" + Continue jump.
2. **Multiple products without forced navigation** → A: two adds, `data-workflow-stage` stays empty.
3. **Draft intact across stages** → A: roster `5,7` preserved across the jump.
4. **Existing saved designs open** → covered by the Chromium smoke (loads Demo Shop) + existing suites (`test_shop_designer_preview_save_publications.js`, `test_shop_designs_api.py`).
5. **Multiple Embeds = one publication** → B2 ("multiple embeds in the design never trigger the duplicate confirmation") + Chromium P3 (multi-embed publish → **one** publication row).
6. **Published, same channel → new confirm** → B: exactly one `window.confirm`, text carries "ANOTHER SEPARATE Discord message" + "does NOT edit, replace, or merge", cites the right message id.
7. **Published, other channel → NO confirm** → B2: zero prompts; exact channel string sent unchanged.
8. **Pending/uncertain keep existing protections** → D: original pending text fires verbatim; both prompts appear together when both conditions hold; UNCERTAIN outcome stays visible; retry demands the deliberate-duplication confirmation.
9. **Exact large-ID comparison** → C-premise + B: the pair `1234567890123456789` / `…788` collapses under `String(Number())` in the browser yet only the exact-matching row is cited; Python side proves `channel_id_text` keeps both distinct while numeric `channel_id` is unchanged.
10. **Double-click Publish = one request** → B3: exactly one POST.

**Python precision regression:**
```
$ OWNER_ID=999999999 /home/user/.cache/nilive-test-env/bin/python -m pytest \
    scripts/test_shop_publications.py::test_channel_id_text_is_exact_for_large_snowflakes -v
PASSED  → exit 0
```
The two IDs `1234567890123456789` / `1234567890123456788` (19-digit Snowflakes; `float()` collapses them — the premise of the JS loss) stay distinct in `list_publications`/`get_publication` only via `channel_id_text`; numeric `channel_id` asserted unchanged.

**Full JS regression suite (canonical):**
```
$ PATH="$HOME/.cache/nilive-test-env/bin:$PATH" bash scripts/run_js_tests.sh
36 harness(es) passed.   → exit 0
```
(35 pre-existing + the new file. This includes `test_shop_publications_ui.js` — "the pending-duplication warning still fires for a snowflake channel" — plus `test_shop_publications_recovery_ui.js` and `test_shop_failed_publication_ui.js`, all green.)

**Python shop suites** (each file in its own pytest process — `phase1_support` isolation guard requires it):
```
test_shop_publications.py                  → exit 0 (24 passed)
test_shop_publisher.py                     → exit 0
test_shop_publisher_api.py                 → exit 0 (21 passed + 15 subtests)
test_shop_publication_reconcile.py         → exit 0 (30 passed)
test_shop_failed_publication_unpublish.py  → exit 0 (9 passed)
test_shop_designer_draft_cycle.py          → exit 0 (6 passed)
test_shop_select_menus.py                  → exit 0 (5 passed)
test_shop_designs_api.py                   → exit 0 (27 passed + 7 subtests)
test_shop_categories_api.py                → exit 0 (16 passed)
FAILED_FILES = 0
```

**Syntax gates:** `node --check` on `shop-publications.js`, `shop-designer.js`, `test_shop_m3_workflow_publish.js` — OK; `ast.parse` on `utils/shop_publication.py` — OK.

## 4. Chromium Preview smoke (FakeREST only — no real Discord)

Server: `/tmp/nilive-preview/run_app.py` (staging SQLite + FakeREST + runtime-only identity), restarted after template changes (pid 29825, port 8080). Verification: `verify_m3.js` → **17/17 passed, exit 0**:

- **W1–W7** workflow: Continue hidden → appears after adding a product → **no forced navigation** → user-triggered jump to Presentation → draft intact → the Embeds-vs-Publications distinction copy is on the page.
- **P1–P8** publish cycle through the real API: first publish = **no confirm, exactly one POST, one publication row even with multiple embeds**; republish into the same channel → **one confirm** carrying the required wording ("ANOTHER SEPARATE Discord message", "does NOT edit, replace, or merge", "multiple embeds stay inside ONE message") → accepted → second POST → **two separate publication rows (two separate messages)**.
- **C1–C2** live API response contains exact `"channel_id_text":"1088248319982006322"` alongside numeric `channel_id`.

Screenshots: `/tmp/nilive-preview/verify/m3_workflow_products.png`, `m3_workflow_presentation.png`, `m3_publish_one_row.png`, `m3_republish_confirm.png`. Live API curl also captured showing `channel_id_text` exact + numeric `channel_id` retained.

## 5. Channel-ID precision (no schema change)

- `utils/shop_publication.py::_record()` emits `channel_id_text = str(int(channel_id))` **in Python, before JSON serialization**; numeric `channel_id` unchanged. No migration; no lifecycle change.
- Frontend: **all** publication-channel matching uses the exact string (`publicationChannelKey` / `publicationChannelExactMatch`); the previous `String(Number(...))` rounding comparison is **removed** from channel matching.
- **Legacy rows** (pre-`channel_id_text` payloads): the pending/uncertain **safety** lock keeps the previous rounded-key fallback (`pendingChannelLocked`) so those protections are **never weaker than before**; the new duplicate confirmation, which requires exactness, stays **silent** for rows it cannot prove exact — documented in code and covered by D2 checks.

## 6. Protections preserved — explicit confirmation

| Protection | State | Evidence |
|---|---|---|
| Pending/uncertain confirmation (original wording) | **Preserved verbatim** | D checks; `test_shop_publications_ui.js` (still green in the 36-harness run) |
| UNCERTAIN transport outcome + deliberate-duplication retry | **Preserved** | D: "an unknown transport outcome stays visibly UNCERTAIN" + retry confirm |
| Replacement flow (`replacement_sending` / `replacement_send_uncertain` locks, Authorize replacement retry, Update/Unpublish) | **Untouched** | `test_shop_publications_recovery_ui.js` green |
| Failed-publication handling (Unpublish of failed orphans) | **Untouched** | `test_shop_failed_publication_ui.js` green |
| Warning-ack flow (preview warning acknowledgment before publish) | **Untouched** | existing confirm block kept verbatim after the new one |
| In-flight lock + double-submit (`publishInFlight`) | **Preserved** | B3: double-click = exactly one POST |
| Server-side validation + strict Preview/Publish gate | **Untouched** | M2 suites green |
| Multiple embeds never trigger the new confirmation | **By construction + tested** | guard reads publication rows only; B2 + Chromium P3 |
| Republish guard scope | **Only** `status === 'published'` + same design + **exact** channel | B, B2, D2 |

The new confirmation is placed **before** the preserved pending/uncertain confirmation; both fire in sequence when both conditions hold (D check), and cancelling at the first prompt sends nothing (B check).

---

**Status: M3 delivered. Awaiting approval. No M4 work was started.** No commit/PR/merge/deploy/production restart was performed.
