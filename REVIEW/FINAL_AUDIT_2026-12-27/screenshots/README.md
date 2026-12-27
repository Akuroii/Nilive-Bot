# Final-audit screenshots — 2026-12-27

Method (honest limits):

- `embedbuilder-*.png` — **real pages**: local Flask dashboard (temp DB,
  mocked Discord HTTP, seeded owner) rendered in headless Chromium
  (playwright-core + @sparticuz/chromium). Desktop 1600×1000, mobile 390×844.
  Google Fonts unreachable from the sandbox, so headings fall back to a
  system serif; font roles themselves are pinned by
  `tests/test_dashboard_design_tokens.py`.
- `embedbuilder-discord-preview.png` — crop of the same real page showing the
  Live Discord Preview rendering a filled sample embed. Preview palette is
  Discord's own (#313338 chat, #2b2d31 embed) — unchanged by the design pass.
- `afk-embeds-offline-render.png` + `afk-embeds.json` — **offline mirror**:
  the six embed payloads were produced by the actual `cogs/afk.py` builders
  (fake user/guild, no Discord connection) and rendered in a Discord-palette
  HTML mirror. Custom emoji codes (`<a:AFK:...>`) appear as raw markup in the
  mirror; Discord renders them as emoji. The long-content line overflows the
  mirror's fixed width (Discord wraps) — truncation itself is builder-side
  and test-covered. Use `afk-embeds.json` as the authoritative payloads.
