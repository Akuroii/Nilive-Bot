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
- `threads-picker-v2.png`, `threads-resolve-offer.png`, `threads-resolve-error.png`,
  `threads-sent-v2.png` — **real page, mocked Discord HTTP** (local Flask +
  headless Chromium, desktop): corrected thread contracts run verified
  (bare `GET /guilds/{id}/threads/active`, membership via
  `/thread-members/@me`, wrong `/members/@me` never called); send picker
  excludes voice/stage/forum while the mention picker still lists them;
  typing an off-list snowflake offers “Use this ID”, resolves server-side,
  and the archived thread is reopened then posted to (status shows the
  7-day inactivity note); a deleted ID shows the explicit inline error.
  jQuery/select2 pinned CDN builds were served from identical local npm
  copies because the sandbox cannot reach CDNs. Not live Discord.
- `classic-filled.png`, `classic-sent.png` — **real page, mocked Discord**:
  full Classic workflow drive (all embed fields → preview, mention
  insertion, JSON Bridge export→re-import→apply, template save/load,
  send) at HEAD 85a659a, 9/9 verdicts PASS.
