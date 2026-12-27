# Nero Dashboard — design system audit & decisions

Scope of this document: the live dashboard under `dashboard/` (templates in
`dashboard/templates/`, styles in `dashboard/static/css/`, JS in
`dashboard/static/js/`). Root-level HTML/CSS duplicates elsewhere in the repo
are out of scope and untouched.

Baseline: `main` @ `c8afe31` (PR #196 merged). Audit performed against that
baseline before any styling change.

## Agreed design direction (recovered requirements)

- **Identity:** Diabolic Esper. Dark elegance, restrained and deliberate.
- **Violet budget:** controlled. Primary violet reference `#7f4ee6`. Avoid
  excessive violet surfaces, glow, gradients and decorative effects.
  White text on `#9b6bff` is forbidden where contrast is insufficient
  (measured 3.53:1 — fails WCAG AA). The Discord Embed preview palette
  (Discord brand colours in the embed/message previews) is preserved as-is;
  it is content, not dashboard chrome.
- **Typography:**
  - Instrument Serif — display headings only.
  - Geist — interface and body text.
  - Geist Mono — numbers, technical values, code.
  - No other font families.
- **Architecture:**
  - `dashboard/static/css/tokens.css` — single source for colour/font/radius
    tokens (dark + light), loaded before `main.css` everywhere `main.css`
    loads. (Final audit 2026-12-27: no spacing scale was ever defined or
    approved — an earlier draft of this line claimed one; corrected here
    rather than inventing tokens.)
  - `dashboard/templates/macros/ui.html` — shared UI macros for patterns that
    actually repeat (stat cards, empty states, badges, card titles).
  - Legacy variable names (`--bg`, `--text2`, `--accent`, …) remain as the
    role names so existing page CSS keeps working unchanged.

## Research references (consulted before visual decisions)

GitHub (the applicable references — token-first dashboard restyles):

1. `MILTONADINA/agile-graph` PR #390 — dark board theme through design
   tokens: one token block, every hard-coded colour replaced by a role
   token, old token names kept as aliases, display/body/mono fonts, focus
   outline on every interactive element; its contrast guard caught a faint
   ink colour below WCAG AA and the fix was to raise the token value.
   → Adopted: role tokens in one file, legacy names preserved, contrast
   verified numerically, focus-visible coverage.
2. `c10dev/fanout` PR #172 — tokens-only dashboard step: violet accent with
   *separate* light/dark accent values, hairline borders, restrained radii,
   status colours keep their meaning.
   → Adopted: one violet identity (`#7f4ee6`) with theme-specific
   text-safe variants; status colours unchanged in meaning.
3. `Alessandro-Incantalupo/design-tokens` — palette / brand / roles layers;
   the brand layer separates the accent *fill* from `--brand-on-accent` and
   `--brand-accent-text`, and every text/control pair is contrast-checked.
   → Adopted: `--accent` (fill, white text on it passes) split from
   `--accent-text` (violet used as text/icons on dark surfaces).

Typography references (blogs surfaced by search; no directly usable Reddit
thread was returned, and none was needed — the type pairing itself was
already agreed):

4. Serif display heading + sans body pairing reads editorial and deliberate
   on dashboards; numerals belong in a mono/tabular face.
   → Supports the agreed Instrument Serif / Geist / Geist Mono split.
   One consulted source argues against loading a separate mono font for
   counts; the agreed requirement explicitly prescribes Geist Mono for
   numbers/code, so the agreed decision stands.

Nothing was copied from these projects; they informed token architecture
and contrast practice only.

## Gap matrix (baseline audit)

| Area | Existing state | Agreed requirement | Gap | Planned action |
|---|---|---|---|---|
| Design tokens | No `tokens.css`. Colour vars lived in `main.css` `:root` blocks; page sheets defined their own ad-hoc vars (`--cmd-*`, `--module-*`, `--stat-glow`) | `tokens.css` as single source, loaded before `main.css` | **Missing** | Create `tokens.css` (dark/light roles, violet scale, fonts, radii, focus); remove colour definitions from `main.css` `:root` (keep `color-scheme`, pinned by `test_dashboard_stabilization_audit.py`); load tokens before `main.css` in `base.html`, `login.html`, `errors/*.html` |
| Typography | Inter (UI) + JetBrains Mono/Fira Code/ui-monospace mixed across sheets; no serif at all | Geist UI, Geist Mono numbers/code, Instrument Serif display headings only | **Missing / wrong families** | Load the three agreed families; `--font-sans/--font-display/--font-mono` tokens; body → Geist; `code`, stat values, kbd, IDs → Geist Mono token; display font only on topbar title, overview hero, login heading, error codes, server-select title |
| Violet identity | `--accent: #8b5cf6` (dark) — white text on it measures **4.23:1 (AA fail)** for primary buttons; `#7f4ee6` appears nowhere | `#7f4ee6` primary; white on `#9b6bff` forbidden where insufficient | **Wrong primary + contrast defect** | `--accent: #7f4ee6` both themes (white on it 5.08:1 ✓); hover `--accent-hover: #6a36c9` (7.04:1 ✓); add `--accent-text` (#b49aff dark / #6a36c9 light) for violet-as-text (links, code, save-state, icons) where `#7f4ee6` on dark is only 3.70:1 |
| Muted/status contrast (light) | `--text3: #999999` = **2.85:1** on white; `--warning #b8860b` = 3.25:1 as text; `--success #2d8a4e` = 4.32:1 as text | Readable contrast everywhere | **Defects** | Light `--text3: #5f6b7a` (≥4.84:1 on all light surfaces); add `--success-text`/`--warning-text`/`--danger-text` role tokens, used by `.text-*`, `.badge-*`, save-state |
| Violet restraint | 27 gradients in CSS; violet glows on body background, sidebar logo (gradient + shadow), nav-active gradient, primary-button gradient+shadow, command-palette tint, overview stat/module blurred colour blobs (`::after` + blur), overview primary button gradient | Controlled violet; avoid excessive surfaces/glow/gradients | **Partially implemented (excess decoration)** | Flatten dashboard chrome surfaces (cards, stats, buttons, nav, logo, overview cards/actions/alerts) to flat token surfaces; remove decorative blur glows; keep page-specific *neutral* surface tints in `command-manager.css` (deferred, see below) |
| Shared UI macros | Only `macros/user_identity.html` exists. Stat-card, empty-state, badge and card-title markup is hand-copied per page | `macros/ui.html` with reusable patterns where repetition is real | **Missing** | Add `ui.html`: `stat_card`, `empty_state` (caller body), `badge`, `card_title`. Adopt in `general/health.html` and `general/backups.html` (server-rendered, no JS selectors on those nodes). A generic page-header macro was considered and deferred: the only bespoke page header is the overview hero, whose markup its stylesheet targets directly |
| Shared shell styles | Sidebar/nav/logo styles live in inline `<style>` blocks in `base.html`; the select2 override block there duplicates `main.css` (loaded after it, so the copy wins ties) | Shared styling in CSS files via tokens | **Partially implemented (duplication)** | Move shell styles verbatim into `main.css` (appended where they keep cascade order), flattened per violet budget; delete the duplicated select2 block from `base.html` after verifying `main.css` is a superset |
| Standalone pages | `login.html` + `errors/403/404/500.html` load Inter + `main.css` only, own inline styles, no tokens file, no display font, no focus-visible for the Discord button | Same tokens/typography/focus rules as the shell | **Missing** | Add `tokens.css` link before `main.css`, agreed font stack, display heading treatment, `:focus-visible` on the login button/checkbox row |
| Embed/Message builders | `embed-composer.css` etc. use JetBrains Mono stacks; preview colours are Discord brand colours | Geist Mono for code; preserve Embed palette | **Partial (fonts only)** | Font-family token swaps only (`var(--font-mono, …)` with system fallback). No preview colour changes. Violet-as-text links in the composer switch to `--accent-text` |
| Page-specific sheets | `command-manager.css`, `message-builder.css`, `shop-*.css` reference `--accent` for hover borders/focus | Consistent tokens | **Mostly satisfied** | Font token swap; `--accent` redefinition flows through automatically. Their neutral blue-grey surface gradients are **deferred**: they are subtle tints, not violet glow, and restyling them is churn beyond the agreed identity fix |
| Accessibility baseline | `:focus-visible` global rule, reduced-motion block, sr-only, labelled palette — already present | Focus states, reduced motion, contrast | **Already satisfied (core)** | Keep; extend focus colour to `--accent-text`; fix the contrast defects above |
| Responsive behaviour | Sidebar drawer ≤768px, stacking grids, scrollable tables, touch targets — already present in `main.css`/`overview.css` | Usable across screen sizes | **Already satisfied** | No layout-structure changes; re-verify at mobile width in preview |
| JS behaviour | Dashboard JS untouched by design work | No functionality changes | **Already satisfied** | No JS edits |

## Classification summary

- **Missing agreed work:** `tokens.css`; `macros/ui.html`; agreed font families.
- **Partially implemented:** violet identity (close hues, wrong primary,
  failing white-on-accent contrast); shared shell styling (inline copies).
- **Already satisfied:** Discord Embed palette; focus-visible/reduced-motion
  foundations; responsive shell; `user_identity` macro pattern.
- **Existing defects:** white on `#8b5cf6` 4.23:1; light `--text3` 2.85:1;
  light warning/success as text below AA.
- **Never approved (not doing):** restyling every page's inline styles
  (~800 `style=` attributes), generic page-header invention, root-level
  duplicate cleanup, any route/API/JS behaviour change.

## Acceptance tracking (final)

| # | Requirement | Status | Evidence |
|---|---|---|---|
| 1 | `tokens.css` single source, loaded before `main.css` everywhere | **Completed & verified** | `tokens.css` (both themes, complete token sets); load-order pinned by `tests/test_dashboard_design_tokens.py`; Flask serves it (200) |
| 2 | Geist / Geist Mono / Instrument Serif; no other families | **Completed & verified** | Font links in `base.html`, `login.html`, `errors/*.html`; body→Geist, code/stats/kbd/IDs→Geist Mono, display headings→Instrument Serif (topbar, overview hero, login, error codes); test asserts no Inter/JetBrains/Fira references remain in `dashboard/` CSS/templates |
| 3 | Violet `#7f4ee6` primary; white-on-`#9b6bff` rule; AA white-on-accent | **Completed & verified** | `--accent: #7f4ee6` both themes (white 5.08:1); hover `#6a36c9` (7.04:1); violet-as-text via `--accent-text` (#7f4ee6 alone is 3.70:1 on dark); contrast pinned numerically in tests |
| 4 | Controlled violet: no excessive surfaces/glow/gradients | **Completed & verified** | Flattened body/cards/stats/buttons/nav/logo/overview surfaces; removed blurred glow pseudo-elements and button/logo/topbar gradients. Remaining gradients: none in `main.css` chrome or `overview.css`; page-sheet neutral tints deferred (row 9) |
| 5 | Discord Embed palette preserved | **Completed & verified** | `embed-composer.css` diff touches only editor-chrome font stacks and text-token colours; zero preview/Discord hex changes (reviewed hunk-by-hunk) |
| 6 | `macros/ui.html` for real repetitions | **Completed & verified** | `stat_card`, `empty_state` (caller), `badge`, `card_title`; adopted in `general/health.html` + `general/backups.html` with byte-equivalent rendered markup (all branches rendered); pinned by tests. Generic page-header macro **deferred with reason**: only one bespoke hero exists (overview), already styled by its own sheet |
| 7 | Shared shell styles in CSS, no duplicated inline blocks | **Completed & verified** | Sidebar/nav/logo rules moved verbatim to end of `main.css`; duplicated select2/spinner block removed from `base.html` after rule-by-rule superset check against `main.css` |
| 8 | Readable contrast (muted + status text, both themes) | **Completed & verified** | Light `--text3` 2.85:1 → `#5f6b7a` (≥4.84:1); `--success-text`/`--warning-text`/`--danger-text` role tokens adopted across sheets; all 8 pinned pairs ≥4.5:1 in both themes (tests) |
| 9 | Page-specific sheets (`command-manager`, `message-builder`, `shop-*`) token-consistent | **Completed** (fonts + text tokens); neutral surface gradients **deferred with reason** — subtle blue-grey tints, not violet glow; restyling them is churn beyond the agreed identity fix |
| 10 | Standalone pages (login/errors) on the same system | **Completed & verified** | tokens.css link, agreed fonts, display headings; screenshots in `REVIEW/design-system-2026-12-26/` |
| 11 | Accessibility foundations (focus, reduced motion, sr-only) | **Already satisfied**, extended | Existing `:focus-visible`/reduced-motion kept; focus ring colour moved to `--accent-text` for visibility on dark |
| 12 | Responsive shell behaviour | **Already satisfied**, verified | No layout-structure changes; mobile (390px) before/after screenshots reviewed, no overflow |

### Additional defects found during implementation (fixed in scope)

- **Light-theme topbar rendered dark with an unreadable title.**
  `--surface-glass`, `--border-soft` and `--accent-glow` were defined
  only in the dark `:root` block and leaked into light theme. Fixed by
  the complete-token-set rule in `tokens.css` (and pinned by test).
  Visible in `REVIEW/design-system-2026-12-26/before/overview-1440x900-light.png`.
- **Light-theme overview module links/icons at 1.6–2.4:1** (dark-theme
  pastels on white). Added darker light-step colours (≥4.5:1 links).
- **`.na-input` used undefined `var(--text1)`** — fell back to inherited
  colour. Now `var(--text)`.
- **White hover text on `--danger` fills** (`#fb7185` ≈ 2.9:1): added
  `--on-danger` (dark `#2a060d`, light `#ffffff`, both ≥4.5:1 on their
  danger fill) for `.btn-danger:hover`, `.btn-logout:hover`, `.toast.danger`.
- **Overview stat/module blurred glows** and **violet gradients** on
  primary buttons/logo/nav-active — removed per the violet budget (row 4).

### Verification summary (see PR for full detail)

- `scripts/run_python_tests.py dashboard`: 11 passed (10 baseline + new
  design-token suite), 1 known pre-existing failure
  (`scripts/test_afk_dashboard.py` ast bug, documented in
  `docs/TESTING.md`), 1 skipped — identical to baseline otherwise.
- `tests/test_embed_footer_paths.py`: pass (embed send/template paths,
  PR #196 behaviour untouched).
- All 46 templates compile under Jinja2; health/backups macro branches
  rendered both ways; `node --check` clean on all dashboard JS;
  `npm run lint:js` + `test:dom` pass; full JS suite 39/40 with the one
  failure (`test_dashboard_streak_prestige_mvp.js`) documented
  pre-existing on `main`.
- `git diff --check` clean. No JS, route, API, permission, schema or
  root-level files changed.
