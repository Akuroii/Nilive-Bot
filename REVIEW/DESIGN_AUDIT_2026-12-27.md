# Dashboard design audit — requirement-to-evidence (§6)

Scope: PR #198 design system checked against the agreed requirements
(recovered from `dashboard/DESIGN.md`, `tokens.css` and the token tests —
not treated as automatically true). Verdicts: ✅ verified · ⚠️ partial ·
⛔ blocked · 🔒 needs owner decision.

Method: token files + templates read directly; contrast computed with the
WCAG relative-luminance formula (same math as
`tests/test_dashboard_design_tokens.py`); inventories via grep;
screenshots from real Chromium renders (local Flask, mocked Discord;
Google Fonts unreachable in the sandbox, so screenshot type is
**fallback** — font roles are pinned by tests, not by the pictures).

## Requirement matrix

| Requirement | Evidence | Verdict |
|---|---|---|
| Diabolic Esper dark elegance; single violet budget `#7f4ee6` | `tokens.css`: dark `--bg #070a14`, `--accent #7f4ee6`; pinned by `test_violet_primary_is_the_agreed_value`. White on accent = **5.08:1** (AA). No lighter violet used as fill (rule documented in tokens.css header). | ✅ |
| Instrument Serif = display only; Geist UI; Geist Mono numbers/mono | `--font-display/--font-sans/--font-mono` tokens. `--font-display` used only for `.topbar-title` (page heading), login `h1`, and 80px error codes — grep-verified, never body text. `test_agreed_families_are_the_only_ones_referenced` + font-load test pass. Screenshots show fallback serif/sans (sandbox has no fonts) — labelled limitation. | ✅ (tests); ⚠️ screenshots fallback-only |
| Dark/light tokens complete; load order tokens → main.css | Every colour token defined in both theme blocks (`test_every_colour_token_defined_in_both_themes`); base.html + login + errors load tokens.css before main.css (`LoadOrderTests`). Light screenshots: `design-eb-desktop-light.png`, `design-eb-mobile-light.png`. | ✅ |
| Text contrast AA (4.5:1) for normal text on real surfaces | Computed table below. **One real defect found and fixed this commit**: dark `--text3 #74819a` was 4.43:1 on `--bg3` (cards) and 4.04:1 on `--bg4` → changed to `#7f8ca6` (bg3 5.14:1, bg4 4.68:1, bg2 5.56:1); pairs added to `ContrastTests.PAIRS`. All other pairs pass in both themes (see table). Light `--text3` passes everywhere (thinnest: bg4 4.58:1). | ✅ after fix |
| Visible focus (`:focus-visible`) | Global `:where(a[href],button,input,select,textarea,[tabindex]):focus-visible` outline in main.css + form-control overrides + 27 `:focus-visible` rules total (toasts, chips, resolve button…). Keyboard path exercised in Chromium (select2 search typing, Enter-on-“Use this ID” handler). | ✅ |
| Shared macros only where genuinely reusable | `macros/ui.html` (stat_card/empty_state/badge/card_title) adopted by health + backups only (grep-verified); no forced adoption elsewhere. | ✅ |
| Responsive / mobile | `design-eb-mobile-dark.png` / `design-eb-mobile-light.png` (390px): single-column stack, preview moves below editor, no horizontal clipping seen. Design-system before/after set (desktop+mobile+light) in `REVIEW/design-system-2026-12-26/`. | ✅ |
| Excessive glow removed **without** mass inline-style edits | Inventory: `--accent-glow` is used only as a 3px focus ring (main.css ×2) and a soft tint (command-manager.css ×1). Templates contain only 3 `box-shadow` occurrences total (none are glows). No blurred violet glows remain; no inline-style mass edits were made (118 pre-existing inline styles in embedbuilder.html untouched). | ✅ |
| Discord preview palette stays Discord-faithful | `git diff c8afe31..HEAD -- embed-composer.css`: editor-chrome changes only (mono → Geist Mono token, `accent` → `accent-text`, `*-text` status vars). Zero preview hexes (#313338 etc.) touched. Preview screenshots (`embedbuilder-discord-preview.png`, light-theme shot) still render Discord's own dark chrome in light theme. | ✅ |
| Before/after visual proof | Before/after pairs: `REVIEW/design-system-2026-12-26/{before,after}` (overview/login/health/backups/404, desktop+mobile+light). Embed Builder: `screenshots/embedbuilder-*.png` (dark), `design-eb-desktop-light.png`, `design-eb-mobile-{dark,light}.png`, thread picker/resolve shots. All after-state shots on this branch; before-state = the design-system set captured at the design commit. | ✅ |

## Computed contrast (WCAG, this audit)

Dark theme (bg `#070a14`, bg2 `#0c1120`, bg3 `#111a2c`, bg4 `#182238`):
text 18.33 · text2/bg2 9.52 · text3/bg2 4.79→5.56 after fix · text3/bg3
**4.43 → 5.14** · text3/bg4 **4.04 → 4.68** · white/accent 5.08 ·
accent-text/bg2 8.07 · danger-text 6.99 · success-text 10.33 ·
warning-text 12.04 · on-danger 6.90.

Light theme (bg `#f0f2f5`, bg2 `#ffffff`, bg3 `#f8f9fa`, bg4 `#e9ecef`):
text 17.06 · text2 7.46 · text3/bg2 5.43 · text3/bg 4.84 · text3/bg4 4.58 ·
accent-text 7.04 · danger-text 5.44 · success-text 5.37 ·
warning-text 5.54 · on-danger 5.44.

## Open items

- ⚠️ Screenshot font rendering is fallback-only in this sandbox (Google
  Fonts unreachable); real Geist/Instrument Serif rendering is pinned by
  `test_dashboard_design_tokens.py`, not visually verified here.
- No other design defects found; no further design changes made.

## Final verification addendum (pre-review pass, HEAD 85a659a)

Design-token suite re-run fresh at this HEAD: PASS (token completeness
both themes, violet pin, AA pairs incl. --bg3/--bg4 muted text, font
families + load order). PR-vs-base diff re-checked: no schema/migration
changes; embed-composer.css diff remains editor-chrome only (preview
palette untouched); only intended non-dashboard files are
`cogs/boost.py`, `cogs/mvp.py`, `utils/boost_roles.py` (Booster #187
port + MVP partial-update).
