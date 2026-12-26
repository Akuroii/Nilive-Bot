# Dashboard design-system pass — before/after screenshots

Captured 2026-12-26 for the design-token PR (branch
`arena/ec5147a0-nilive-bot` against `main` @ PR #196).
See `dashboard/DESIGN.md` for the audit, gap matrix and decisions.

## Method (honest limits)

- Pages were rendered by the **real Flask app** (`dashboard.app`
  test client with a scratch DB + owner session, mirroring
  `scripts/test_dashboard_redesign.py`), then screenshotted with a
  headless Chromium (puppeteer-core + the npm-packed
  `@sparticuz/chromium`, since the sandbox cannot download a browser
  binary from a CDN and has no system Chromium).
- The sandbox has **no outbound access to Google Fonts / CDNs**, so
  these captures use fallback system fonts, not Geist / Geist Mono /
  Instrument Serif. Layout, surfaces, colours and contrast behaviour
  are representative; type rendering will look better in production
  where the real fonts load. Emoji also fall back to tofu boxes in
  the sandbox browser for the same reason.
- Desktop = 1440×900 (full page), mobile = 390×844, light shots via
  `localStorage['nero-theme']='light'` (the dashboard's own toggle).

## Pairs

| File | Surface | Notes |
|---|---|---|
| `login-1440x900.png` | Login (dark) | heading → Instrument Serif; flat background |
| `login-1440x900-light.png` | Login (light) | |
| `login-390x844.png` | Login (mobile) | |
| `overview-1440x900.png` | Overview (dark) | hero/topbar serif, mono stat values, no glows/gradients, flat `#7f4ee6` primary |
| `overview-1440x900-light.png` | Overview (light) | **before: dark topbar with unreadable title** (token leak) + pastel module links; after: white topbar, AA module colours |
| `overview-390x844.png` | Overview (mobile) | drawer shell, stacked actions |
| `health-1440x900.png` | System Health (empty state) | `ui.empty_state` macro |
| `backups-1440x900.png` | Backups (empty state) | `ui.stat_card` / `ui.empty_state` / `ui.card_title` macros |
| `error404-1440x900.png` | 404 page | serif display code |

The before set is the pristine `main` checkout; the after set is the
same pages with only the design-token pass applied.
