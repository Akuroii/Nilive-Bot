# Stage A — reuse or replace, module by module

Scope: `dashboard/static/js/embed/*`. Evidence is from the current tree
(`3426c8fa`), one line per module. The **decision** column is for the
production integration, not a claim that this prototype already does it.

`shopdesigner.html` loads `model.js`, `assets.js`, `store.js`, `validate.js`,
`discord-markdown.js`, `preview.js`, `views/rail.js`, `views/inspector.js`
(`dashboard/templates/manage/shopdesigner.html:13`), and
`shop-designer.js` references only the first six of those namespaces
(`shop-designer.js:198-203`). Nothing in this work edits any of them, and the
prototype's only dependency on them is `discord-markdown.js` (read-only).

| Module | What it owns today (evidence) | Decision | Why |
| --- | --- | --- | --- |
| `embed-composer.js` | The **v1** editor engine used by `/embed-builder`: flat embed shape → `cleanEmbedsForPayload` → wire JSON (`embed-composer.js:858-881`) | **Freeze, do not touch** | It is the old page's only engine. Handoff happens by leaving it alone |
| `embed/model.js` | Normalized document (content, embeds, fields, assets) and the canonical wire payload; `SCHEMA_VERSION = 2`; `toDiscordPayload()` (`model.js:424`); no `components` anywhere | **Extend** | The document envelope is the right base: add `format: 'classic' \| 'v2'` and a `components[]` tree. No third model (see `03-document-model.md`) |
| `embed/validate.js` | Pure `validate(document, limits) → issues[]`; the server renders the limits into the page (`validate.js:6-32`, `ensureLimits`) | **Extend** | Classic rules already correct. V2 needs 40-component / 4000-char / nesting rules. `utils/discord_limits.py:29-31` deliberately has no V2 budgets yet — they belong there, once |
| `embed/preview.js` | Differential renderer over the **payload**: `patch(payload)` reads `payload.content` and `payload.embeds` (`preview.js:632-640`); action rows are not rendered at all | **Extend, then replace for V2** | Payload-driven is the correct boundary; it needs a component renderer (Action Rows today, V2 nodes next). The prototype proves the payload boundary works |
| `embed/store.js` | Single mutation point + undo/redo history (`store.js:125-267`, `canUndo/canRedo`) | **Reuse** | The prototype has no undo; production should. No change needed to the store itself |
| `embed/drafts.js` | IndexedDB draft envelope per `v2:<guildId>:<documentId>`, idle-save, reported failures, read-only v1 import; **attachments are reported as not imported** (`drafts.js:1121-1129`) | **Reuse + close the attachment gap** | The failure contract already matches what the owner asked for. Bytes belong to `asset-store.js`; the draft needs only the link |
| `embed/asset-store.js` | Attachment **bytes** + object-URL lifecycle, quota and degradation paths (`asset-store.js:211-330`) | **Reuse** | Exactly the missing half of draft persistence |
| `embed/assets.js` | Asset identity, MIME normalisation, inline-thumbnail limits (`assets.js:99-150`) | **Reuse** | Unchanged; shared with the shop designer |
| `embed/discord-markdown.js` | Inline markdown + token rendering for Discord's *content* subset; `CONTEXTS` has no heading/subtext context (`discord-markdown.js:77-92`) | **Reuse, extend** | V2 `TextDisplay` accepts `#`/`##`/`###` and `-#`; add a `textDisplay` context. The prototype does that block-level pass in its own preview so the shared file stays untouched |
| `embed/views/rail.js` | Structure tree (message → embeds → fields) with expand/collapse and keyboard nav (`rail.js:338-340`) | **Replace** | The approved direction removes the third column: blocks live in the list and each block *is* its row. The tree's a11y semantics are the model for block headers |
| `embed/views/inspector.js` | Property panel for the selected node (`inspector.js` header, store-only writes) | **Replace** | Inline editing replaces the inspector; keep its rule of writing only through store actions |
| `embed/views/actionbar.js` | Undo · Redo · Copy JSON and their dialogs (`actionbar.js:4-37`, `ORDER`) | **Replace** | New toolbar (server/mode/fixtures/copy-to-V2); Undo/Redo stay as actions |
| `embed/views/statusbar.js` | Save-state / issue announcements (`statusbar.js`) | **Replace (pattern kept)** | The prototype keeps the pattern: one live region, status written from store state |
| `embed/message-builder-page.js` | Page module: wires regions, boot, lifecycle (`message-builder-page.js` header) | **Replace** | New shell (two areas, phone tabs). `nav-lifecycle.js` contract stays the same |
| `embed-composer.css`, `message-builder.css` | Old editor and phase-1 page styles | **Leave alone** | New page gets its own stylesheet; the old page is not restyled |

## Shop designer safety

- `shop-designer.js` consumes `model`, `store`, `validate`, `preview`; the
  production plan changes `preview.js` (component rendering) and
  `model.js` (format + components) **additively**, then runs the existing
  shop tests.
- `views/rail.js` and `views/inspector.js` are loaded by `shopdesigner.html`
  but not referenced by `shop-designer.js`; replacing them for the editor
  still requires keeping their files for that page until the template is
  cleaned up (a separate, approved change).
- `discord-markdown.js` gains a new context; existing context output must stay
  byte-identical (`scripts/test_discord_markdown.js`).

## What the preview build actually loads

`dashboard/templates/manage/embed_builder_preview.html` loads exactly one shared
dashboard module, unchanged: `dashboard/static/js/embed/discord-markdown.js`.
Everything else is new and self-contained
(`dashboard/static/js/embed/nero/editor-{doc,fixtures,preview,draft,app}.js` +
`dashboard/static/css/nero-editor.css`), so it cannot regress `/embed-builder`
or the shop designer. `editor-doc.js`, `editor-preview.js` and `editor-draft.js`
mirror the shapes of `model.js`, `preview.js` and `drafts.js` + `asset-store.js`
so the production port is a move, not a rewrite.
