# Embed Builder UX audit — requirement-to-evidence (§7)

End-to-end audit of the Embed Builder as shipped on `main` + this branch.
Evidence: existing suites (run this round), code inspection, and real
Chromium drives against a local Flask dashboard with mocked Discord HTTP
(labelled as such — nothing here is live-Discord verification).

Key scoping fact: there is **no approved Embed Builder redesign spec** in
the repo. `REVIEW/UX_MESSAGE_FIRST_CONCEPT.md` is a Shop-scoped concept
explicitly **not** an EB spec, and the PR #198 font-token pass is not
redesign proof. So: audit + fixes for confirmed defects only; any new
layout direction is ⛔ until the owner approves an EB spec.

| Area | Evidence | Verdict |
|---|---|---|
| Layout / hierarchy / spacing / responsive | Real renders: desktop dark (`embedbuilder-desktop.png`), mobile dark, desktop light + mobile light (`design-eb-*.png`, this commit). Single-column stack on mobile; cards/sections coherent in both themes. | ✅ current layout verified |
| New EB layout/redesign | No approved EB spec exists (Shop concept doc is not one). Exact missing decision: owner-approved EB layout spec/wireframe. | ⛔ blocked |
| Content + embed limits & validation | Composer normalizer truncates with warnings: title/author 256, description 4096, footer 2048, field name 256 / value 1024, total 6000 (`embed-composer.js`); description counter + `maxlength=4096`; content counter 0/2000. Server: ≤25 buttons, ≤25 options/menu, 5-row assembly, attachment caps (100 MiB total, per-file guild limit, 25 MiB request), nonce dedupe. Suites: `scripts/test_embed_composer.js` ✅, `tests/test_embed_footer_paths.py` ✅ | ✅ |
| Author / footer / footer-icon / images / thumbnail / color | Footer-icon save/send protections + validation: `tests/test_embed_footer_paths.py` ✅ (icon-only footers, bad-URL rejection), `scripts/test_embed_footer_icon.js` ✅. Color swatches + hex field visible in renders; image/thumbnail URL fields present. | ✅ |
| JSON import / edit / export round-trip | JSON Bridge modal (import / export-studio / export-discord) wired to `parseMessageJson` / `exportStudioJson` / `exportDiscordJson`. `scripts/test_embed_json_bridge.js` ✅ — includes Nero Studio v1 full-fidelity export → re-import equality, Discohook/multi-message warnings, truncation warnings. | ✅ |
| Templates CRUD | Save/list/load/delete endpoints exercised by footer-paths suite (template save incl. footer validation) ✅; template select renders in Chromium shots. | ✅ |
| Attachments + limits + draft recovery | `scripts/test_embed_attachments.js` ✅, `scripts/test_embedbuilder_attachment_logic.js` ✅; upload-limit endpoint serves guild per-file cap. Draft recovery verified in Chromium this round: typed content → reload → restored verbatim. | ✅ |
| Role buttons / Action Select Menus / Action Sets / permissions | `tests/test_action_select_menus.py` ✅, `scripts/test_action_menus_composer.js` ✅ (in `npm test` run). Action Sets are guild-scoped server-side; send requires API permission + CSRF (`tests/test_dashboard_api_security.py` ✅). | ✅ |
| Channel/thread select / confirm / status / errors (this PR) | `tests/test_embedbuilder_threads.py` 25/25 ✅; Chromium 14/14 verdicts ✅ (picker excludes voice/stage/forum from sends, mention picker unaffected; ID-resolve offer + deleted-ID error; archived-thread reopen send with 7-day status note; correct `/thread-members/@me` + bare active-list calls; resolve→PATCH→POST order). | ✅ (mocked Discord) |
| Keyboard / focus / mobile | Global `:focus-visible` rules (see design audit); resolve footer is a real `<button>` with Enter activation and `aria-live` error text; both pickers keep native-`<select>` fallback when jQuery/select2 unavailable (verified: picker fully usable with CDN blocked). Mobile renders verified. | ✅ |
| Discord preview faithfulness | Preview chrome unchanged by PR (diff-verified, see design audit); preview renders Discord palette in both themes. | ✅ |

## Confirmed gaps found & fixed this round

1. Thread API contract defects (wrong membership route, invented active
   pagination, silent archived truncation, no ID search, unsupported send
   destinations, unexplained 10080) — fixed in commit `70b2027`, covered
   by the threads suite + Chromium run (`050cd3a`).
2. Dark muted-text contrast 4.43:1 on cards — fixed in this commit
   (`--text3` token + pinned contrast pairs).

## Blocked

- ⛔ Embed Builder **redesign/layout change**: no approved EB spec exists.
  Missing decision: owner-approved EB layout spec (the Shop concept doc
  must not be adopted as one).
- 🔒 Forum/media **posting** (creating threads in forum parents) is a
  future capability, explicitly out of scope: forum/media parents are
  excluded from send destinations and reported, never converted.

## Final verification addendum (pre-review pass, HEAD 85a659a)

Fresh end-to-end Chromium drive of the existing Classic workflow (real
page + real select2/jQuery, mocked Discord HTTP): content + all embed
fields (title/author/footer/footer-icon/thumbnail/image/description/
color) → live preview reflects them; toolbar mention inserts `<#100>`
at cursor; JSON Bridge studio export → re-import → Apply restores the
editor (footer icon_url, color int and mention all preserved); template
save → list → load restores the embed; send to a text channel succeeds
with the confirm gate. 9/9 verdicts PASS (screenshots:
`classic-filled.png`, `classic-sent.png`). Focused suites re-run fresh
at this HEAD: threads, footer-paths, design-tokens, action-select,
cloud-uploads, booster-entitlement, boost-delivery, boost-tamper,
mvp-phase3 — all PASS; `lint:js` + `test:dom` PASS; `npm test` 38/40
harnesses (2 failures verified identical at base c8afe31).
