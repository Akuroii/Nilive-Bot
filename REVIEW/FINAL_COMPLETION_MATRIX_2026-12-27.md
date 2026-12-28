# PR #198 — final completion matrix (2026-12-27, HEAD d45e530)

Requirement-to-evidence for the complete PR (12 commits, 75 files,
+3801/−768 vs base `c8afe31`; counts verified against GitHub PR data and
`git diff --shortstat` at d45e530). Detail lives in `REVIEW/DESIGN_AUDIT_2026-12-27.md` and
`REVIEW/EMBEDBUILDER_AUDIT_2026-12-27.md`; this page is the roll-up with
fresh final-pass evidence. ✅ implemented+verified · ⚠️ verified with
labelled limits · ⛔ blocked on owner decision · 🔒 owner-only decision.

| Requirement | Implementation evidence | Verification evidence | Verdict |
|---|---|---|---|
| Design tokens: violet `#7f4ee6`, both themes complete, load order | `tokens.css` (both blocks), base/login/errors load it before main.css | `test_dashboard_design_tokens.py` PASS (re-run final pass) | ✅ |
| Typography: Instrument Serif display-only, Geist UI, Geist Mono | Token roles; display font only on topbar title/login h1/error codes (grep) | Font-family + load tests PASS; screenshots fallback-only (sandbox) | ✅ / ⚠️ screenshots |
| Contrast AA incl. muted-on-card text | Dark `--text3` fixed 4.43→5.14:1 on `--bg3` | Computed WCAG table in design audit; pairs pinned in tests | ✅ |
| Responsive + light/dark + focus-visible | Media queries; global `:focus-visible` rule | Desktop/mobile × dark/light screenshots; Chromium keyboard paths | ✅ |
| Discord preview palette unchanged | embed-composer.css diff = editor chrome only (token migration) | Diff-inspected; preview screenshots in both themes | ✅ |
| Classic EB: multi-embed fields, author/footer/icon/images/thumbnail/color | Composer + server validation (256/4096/2048/1024/6000, footer-icon rules) | Chromium 9/9 drive; composer/footer suites PASS | ✅ |
| JSON Bridge import/export/round-trip | parse/export studio+Discord, warnings, apply flow | `test_embed_json_bridge.js` PASS (full-fidelity round-trip asserted) | ✅ |
| Templates save/load/delete + old-template compat | Template endpoints; footer validation on save | footer-paths suite PASS; Chromium save→list→load PASS | ✅ |
| Attachments + limits + cloud uploads | Caps (100 MiB total, per-file, 25 MiB request), nonce dedupe | attachments/cloud-uploads suites PASS | ✅ |
| Role buttons / Role Selects / Action Selects / Action Sets + restart | Existing systems, untouched semantics | `test_action_select_menus.py` PASS incl. `test_08` publish→restart-restore; composer JS PASS | ✅ |
| Thread destinations: listing contracts | Bare active call; archived `before` cursors; `/thread-members/@me` fail-closed; `threads_truncated` | Threads suite 26/26 (mocks enforce contracts, wrong-route tripwire) | ✅ |
| Thread search by name + full ID; verified resolve | Scoped matcher + `/channels/resolve` (guild/type/membership server-verified) | Suite resolver tests + Chromium 14/14 (offer/select/error/send order) — **all against mocked Discord HTTP; no live Discord send was tested** | ✅ (mocked) |
| Send-time safety: fresh resolve, archived/locked, no parent fallback, allowlist | `embedbuilder.py` gate + thread prep; success only on Discord confirm | Suite state/error tests + Chromium PATCH→POST sequence (mocked Discord) | ✅ (mocked) |
| Thread destination survives an actual process/bot restart | Destination IDs are snowflakes re-resolved fresh at every send; templates persist them like any channel ID | **Not explicitly tested**: no restart test exists in the threads suite (Action-Set restart restore *is* tested, test_08; browser draft recovery tested page-reload only). ID-resolution proof ≠ restart-persistence proof | ⚠️ not explicitly tested |
| Mention/other pickers unchanged | Opt-in attrs only (`data-channels-threads`, send-only resolve/allowlist) | Chromium: mention picker still lists voice; option diff verified | ✅ |
| Booster remediation (entitlement, managed roles, tamper) | `cogs/boost.py`, `utils/boost_roles.py` port of #187 | booster-entitlement/delivery/tamper suites PASS (re-run final pass) | ✅ |
| MVP partial config updates | `/mvp_setup` preserves omitted settings (hunk only) | mvp-phase3 PASS | ✅ |
| AFK Paid Curiosity (price/thumbnail/emoji/unlock) | **Not implemented — no semantics exist anywhere** (git-history pickaxe + repo/PR/issue search all empty) | `REVIEW/AFK_PRICE_DECISION_REQUIRED.md` (11 exact decisions, integration points ready) | ⛔/🔒 owner decisions 1–11 |
| AFK lifecycle/copy/privacy (existing) | Untouched approved behavior | `test_afk` PASS (1 known-failing dashboard variant in expectations) | ✅ |
| No schema changes; no unrelated files | Diff scan: zero CREATE/ALTER; only intended cogs files outside dashboard | `git diff c8afe31..HEAD` inspected (75 files) | ✅ |
| Docs/PR description accuracy | DESIGN.md + audit matrices + PR body updated each pass | This matrix + final PR body section | ✅ |

## Test evidence (final tree d45e530; code identical to 85a659a — eb956f7 and d45e530 are docs-only)

- Focused (re-run this pass): afk, threads, footer-paths, design-tokens,
  action-select, cloud-uploads, api-security, booster×3, mvp-phase3,
  command-access — PASS (0 new failures; afk-dashboard + command-access
  are recorded known-failing in `scripts/test_expectations.txt`).
- JS: `lint:js` PASS, `test:dom` PASS, `npm test` 38/40 — 2 failures
  reproduced identically at base c8afe31 (worktree check).
- Full Python battery: 198 files, 175 passed, 17 known-failing, 4 flagged
  — all 4 reproduced at base or solo-pass (parallel-load flake).
- Chromium: threads 14/14, Classic workflow 9/9 — **entirely against
  mocked Discord HTTP. No live send to Discord was performed or tested**
  in either workflow.
- CI: Graphify NEUTRAL only; no test CI on this PR. Live Discord: none claimed.
- Issue #157 (Action Select Menus) remains **open by design**; closing it
  is the owner's decision (implementation is merged/tested; acceptance
  sign-off is the owner's).
