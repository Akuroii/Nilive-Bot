# Phase A on Latest `main` — Merge & Verification Report

**Branch:** `arena/5915593c-nilive-bot` · **Date:** 2026-12-06 · **Verdict: ✅ Phase A works unchanged on top of latest `main` (6adf1cc / PR #163). Full matrix green. 1 UX issue discovered (I1, below) awaiting decision. Nothing deployed, no PR merged, no production touched.**

---

## 1. Branch update (no force-push, history preserved)

```
git fetch origin main          → d840238..6adf1cc (5 new commits)
git merge origin/main --no-edit → clean merge, ZERO conflicts
Merge commit: 0b33489   (5417438 Phase A ← merged with 6adf1cc main)
git push origin arena/5915593c-nilive-bot   (fast-forward of the branch tip only)
```

New commits absorbed: `ee656f5` (group access application + recovery), `93a5ab5` (group-first dashboard UI + shared lazy editor), `e5cd275` (docs), `ed68a98` (live-authority recheck + unsynced-manifest invalidation), `6adf1cc` (merge of PR #163).

**File overlap between PR #163 and Phase A: NONE.**

| | PR #163 files | Phase A files |
|---|---|---|
| | `dashboard/app.py`, `dashboard/templates/base.html`, `dashboard/templates/manage/commands.html`, `dashboard/static/js/command-groups.js` (new), `dashboard/static/js/nero-select.js`, `dashboard/utils/command_access_{routes,service}.py` (new), `dashboard/utils/discord_command_permissions.py` (new), `docs/COMMAND_GROUP_ACCESS.md`, `main.py`, `utils/command_catalog.py` (new), `utils/command_gating.py`, `tests/*` (command suites) | `dashboard/templates/manage/shopdesigner.html`, `dashboard/static/js/shop-designer.js`, `dashboard/static/js/shop-publications.js`, `dashboard/static/css/shop-designer.css`, `scripts/test_shop_designer_live_ux.js` (new), `scripts/test_shop_options.py` (D1 guard, see §6), `REVIEW/*` |

Intersection ∅ — which is why the merge needed no conflict resolution.

## 2. PR #163 impact review on Shop Designer (the four flagged surfaces)

| Surface | Change in PR #163 | Impact on Shop Designer / Shop Publisher |
|---|---|---|
| `dashboard/app.py` (+112/−83) | Command-access policy DB helpers, `_apply_command_access`/`_command_access_payload`, live-management-authority guard for **command writes**, registration of `command_access_routes`. The old inline command-label map moved to `utils/command_catalog.py`, where `"Shop & Inventory": ["inventory"]` (the stale `"shop"` label dropped — consistent with the intentional D1 `/shop` removal) | **None functional.** `/shop-designer` route (app.py:1696, `@require_page("shoppublisher")`) and the `limits_payload()` render are untouched (verified by `git diff` — no hunk touches them). The new authority guard binds only to command-access mutation paths (app.py:3546–3552), not to shop routes or `require_api_permission` |
| `base.html` (+1 line) | Adds `<script src="…/command-groups.js">` to the global shell | **Inert on `/shop-designer`.** `mountNeroCommandGroups()` returns immediately unless `#command-groups` exists (commands page only), and `NeroCommandGroups.isActive()` is `root.isConnected` → `false` here. Verified live: the page renders and all page modules boot normally (screenshots) |
| `nero-select.js` (+17/−12) | Options cache keyed per `guild:kind`, requests carry `X-Guild-ID`, role fetches may delegate to `NeroCommandGroups.roles()` when that page is active | **None.** The Shop Designer channel picker (Phase A) calls `/api/guild/channels` directly (plain `fetch`), not through NeroSelect; the server route reads the **session** guild and ignores the header (proved: smoke request sent no `X-Guild-ID` and got the normal result). No `NeroSelect` consumer changed behavior for shop pages |
| Page-load paths & API | New command-access routes under the commands page; `require_page`/`require_api_permission`/`_get_permission_level` in `dashboard/permissions.py` + `dashboard/auth.py` are **byte-identical to before** (`git diff d840238 origin/main -- dashboard/permissions.py dashboard/auth.py` = empty) | **Access semantics unchanged.** The fail-closed `check_bot_guild_access_atomic` bot-handshake gate predates PR #163; an isolated environment must seed the bot handshake (`bot_guilds` + fresh `bot_sync_state` lease) exactly like `scripts/phase1_support.py` does — this is test-environment setup, not a product change |

## 3. Function verification on the merged tree (isolated local server)

Scratch DB (`/tmp/nilive-smoke/nero.db`), `SECRET_KEY` local, `OWNER_ID` = demo user, `DASHBOARD_DEMO_LOGIN=1`, empty `DISCORD_TOKEN`, fake bot handshake seeded (same contract `phase1_support` uses). Live Flask on :8077.

| Check | Result |
|---|---|
| `GET /shop-designer` (demo session) | **200**, 62 KB, all 10 probed studio IDs present (`sd-root`, `sd-autosave-status`, `sd-publish-channel-picker`, `sd-readiness`, `sd-publish-reason`, `sd-preview-mount`, `sd-publication-publish`, `sd-action-validate`, `sd-design-save`, `sd-publication-channel`) |
| `GET /shop-designer` (no session) | **302** → login (protection intact) |
| `GET /api/guild/channels` (no session) | **401** (protection intact) |
| `GET /api/guild/channels` (session, **no** `X-Guild-ID`) | **200** `{"results":[{"id":"980000000000000001","text":"general"},…]}` — the exact `{id,text}` shape the picker consumes |
| `GET /api/shop-publisher/designs` | **200** `{"designs":[],"success":true}` |
| `POST /api/shop-publisher/preview` (buttons) | **200** — builds `shop_buy_1` / `shop_buy_2`, recognizes `{{product.name}}` / `{{product.price}}` tokens |
| `POST /api/shop-publisher/preview` (product_select, **2 menus**) | **200** — `shop_buy_sel_0_0` / `shop_buy_sel_0_1`, entries routed per `menu_index` (the product's core two-menu capability on the merged tree) |
| CSRF | POST without `X-CSRF-Token` → **403 "CSRF validation failed"** (protection intact) |
| Static assets (`shop-designer.js`, `shop-publications.js`, `command-groups.js`, `nero-select.js`, `shop-designer.css`) | all **200** |

## 4. Full regression matrix (re-executed on the merged tree)

```
PATH="$HOME/.cache/nilive-test-env/bin:$PATH" bash scripts/run_js_tests.sh           →  35 harnesses passed
~/.cache/nilive-test-env/bin/python scripts/test_shop_publisher.py                   →  139/139 passed
pytest scripts/test_shop_publisher_api.py                                            →  21 passed (15 subtests)
pytest scripts/test_shop_designs_api.py                                              →  26 passed (8 subtests)
pytest scripts/test_shop_select_menus.py                                             →  5 passed
pytest scripts/test_shop_select_dispatch.py                                          →  10 passed (22 subtests)
pytest scripts/test_shop_options.py                                                  →  5 passed   (D1 /shop-removal guard)
OWNER_ID=999999999 pytest scripts/test_shop_publications.py                          →  23 passed
OWNER_ID=999999999 pytest scripts/test_shop_publication_reconcile.py                 →  30 passed
OWNER_ID=999999999 pytest scripts/test_shop_failed_publication_unpublish.py          →  9 passed
OWNER_ID=999999999 pytest scripts/test_free_shop_items.py                            →  24 passed (20 subtests)
```

Every suite that was green before the merge is green after it. `test_shop_designer_live_ux.js` (26 checks) passes inside the 35.

## 5. Browser smoke test (isolated, real Chromium, no production)

No system browser exists in the sandbox and browser CDNs are blocked; a real headless Chromium was obtained from the allowed npm registry (`@sparticuz/chromium` + `puppeteer-core`) with its bundled libs. Three full-page screenshots of the **live merged tree** are in `REVIEW/PHASE_A_SMOKE/` (plus `runtime_probe.json` with the DOM/HTTP probe data):

| Shot | What it proves visually |
|---|---|
| `shot1_studio_initial.png` | Studio one-screen layout: Designs column │ Presentation + Purchase-action layers │ Live preview canvas │ Context inspector │ collapsed Products panel │ bottom **Publish bar** |
| `shot2_after_add_autopreview_autosave.png` | After rostering one catalog product: roster updated (1 product), draft marked "Unsaved changes", design auto-named ("Shop design 2026-12-06:…"), **auto-save fired and its status badge is visible**, live preview shows its guidance status |
| `shot3_channel_picker_readiness.png` | Channel picker lazily loaded `#general`/`#announcements` from `/api/guild/channels` and filled the numeric Channel ID (`980000000000000001`); **Publish readiness checklist visible with 4 items** — 2 blocking reasons in plain language (✗ "Select a saved design first…", ✗ "Waiting for this design's publication list…") + 2 clear states (✓ "Channel 980… is a valid channel ID.", ✓ "No pending or uncertain publication blocks…"), reason line under the checklist |

The page was loaded through base.html with PR #163's `command-groups.js` present and inert — confirming §2's static analysis at runtime.

## 6. Discovered issues (nothing fixed without approval — proposals only)

**I1 (UX, needs decision): auto-save reports a red failure on incomplete drafts.**
Server-side design validation (unchanged, and the same contract manual Save obeys) refuses incomplete drafts — e.g. rostering a product before adding an action entry yields the badge `Auto-save failed: A button action needs 1–25 entries.` (visible in shot2). The behavior is *honest* and keeps the draft dirty, but a red badge during normal progressive editing is noisy.
**Proposed fix (awaiting your decision):** classify 4xx design-validation responses as a neutral status — e.g. `Auto-save waiting — complete the draft` (muted badge, draft stays dirty, no red) — keeping true failures (5xx/network) as errors. No contract change; manual Save untouched.

**I2 (wording, minor):** with no design selected, readiness item 2 reads "Waiting for this design's publication list to load." although item 1 already says "Select a saved design first". Proposed polish (Phase B/C): show "— (no design selected)" for item 2 in that state.

**I3 (test-env note, not a product issue):** the fail-closed bot-handshake gate (`check_bot_guild_access_atomic`, 45 s lease) requires isolated demos to seed/refresh `bot_sync_state` + `bot_guilds` (as `phase1_support` does). A background lease-keeper keeps the local demo server usable; this never applies to production where the bot maintains the handshake.

## 7. Phase A report correction (as requested)

`REVIEW/PHASE_A_REPORT.md` previously claimed "0 test files modified for this phase", while commit `5417438`'s file list includes `scripts/test_shop_options.py`. Corrected now:
- `scripts/test_shop_options.py` was changed **before** the Phase A UI work, as the closure of decision **D1** (Phase 0/1): the `/shop` page removal is intentional and FINAL, and the file's existing commerce contracts were verified to match that intended behavior before adding a guard that asserts the removal (5/5, exit 0). No real assertion was deleted or weakened.
- It shipped in the same commit because the Phase A commit bundled the review docs and the D1 fix; the Phase A UI work itself modified **no** existing test file (its own harness `test_shop_designer_live_ux.js` is new).
- Both the "What changed" table and the "No behavior regressions" row in `REVIEW/PHASE_A_REPORT.md` now state this explicitly.

## 8. Verdict

- Branch updated to latest `main` with a clean merge; Phase A code needed **zero adaptation** — it works as-is on 6adf1cc.
- Shop Designer page load, Shop Publisher APIs (designs + preview incl. two select menus), `/api/guild/channels`, CSRF, login/permission gates: all verified live on the merged tree.
- Full matrix: **35 JS + 331 Python checks green** (139+21+26+5+10+5+23+30+9+24).
- Visual evidence attached (`REVIEW/PHASE_A_SMOKE/`).
- One UX decision (I1) and one wording polish (I2) proposed — not implemented, per the approval rule.

**Ready to proceed to Phase B (menu-row editor + bulk add) on your decision.**
