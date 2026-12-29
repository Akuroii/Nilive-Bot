# Round 2 — parity with `/embed-builder`, and a calmer layout

> **Note on this branch.** The round notes below were written on
> `arena/c13682d3-nilive-bot`, which shipped a preview launcher (a throw-away
> database and an automatic reviewer session) so the editor could be reviewed
> without Discord OAuth. This branch removes that launcher; its mentions below
> are history, not what runs here. See `README.md` at the top of this folder.

The owner's round-2 rule was one sentence: **nothing I already built may be
lost, and no "done" while something is missing, even a small field.** This file
is the accounting. Every control the old page has is listed with where it lives
now and **which automated check proves it**. A row with no test is not done, and
says so.

- Editor: `/embed-builder/preview` (preview build, no login on this launcher).
- Old editor: `/embed-builder` — untouched, byte for byte.
- Evidence: `prototype/nero-editor/tests/test_preview.py` (**125 checks**),
  `scripts/test_nero_legacy.js` (**68 checks**, part of `npm test`).

## 1. The layout change (why it looks different)

| Before (round 1) | After (round 2) |
| --- | --- |
| Header wrapped onto two rows on a phone: brand + subtitle, server, mode, Fixtures, Copy to V2 | **One compact bar**: mark, Classic/V2, `+ Add`, `⋯`. The wordmark hides below 520 px; nothing else changed size |
| Explanatory sentences under "Blocks" and "Preview", and a payload `<details>` in the preview | Removed. The payload lives behind **Developer** in the overflow menu |
| A 6–10 button **palette grid** at the bottom | One grouped **`+ Add`** menu: Content / Interactive / Layout (Layout only in V2) |
| Every button row showed label, role, style, emoji, required role, expiry, boosters | Label / Role / Style / Emoji, then **Restrictions** (required role, expiry, link URL, boosters-only) with a **count badge** when set |
| Fixtures, Copy to V2, JSON, templates scattered | All in the `⋯` menu: Server, Target, Undo/Redo, Templates…, JSON…, Copy Classic to V2, Fixtures…, Developer |

Fonts and tap targets were **not** shrunk: the icon buttons keep 32 px, the
menu items 9 px padding, and `#add-btn` is the same 38 px tall control it was.
The header only got shorter by removing text that repeated what the blocks say.

Proof in the suite: `layout: the header is one compact bar`,
`layout: the old explanatory sentence under the heading is gone`,
`layout: one Add menu, grouped`, `layout: Escape closes the menu`,
`390: the header actions sit on one row`, `390: the header stays compact`,
`390: no horizontal overflow`.

## 2. Parity table — old control → new location → test

### Content and embeds

| Old control (`embedbuilder.html`) | Where it is now | Proving check |
| --- | --- | --- |
| `#eb-content` (content box + 2000 counter) | Text block, edited in place; counter under it | `desktop: inline text edit reaches the serialized payload` |
| `#eb-mention-btn` (channel / role / user) | Toolbar `@` → mention dialog (channels, roles, user id, `@everyone`, `@here`) | `editing: the mention picker inserts into the field` |
| `#eb-emoji-btn` (unicode + server + app emoji + import raw) | Toolbar 😊 → emoji dialog (unicode set, `/api/guild/emojis`, `/api/app-emojis`, `<:name:id>` paste) | `editing: the emoji picker inserts into the field` |
| `#eb-embeds-list`, `#eb-add-embed`, `#eb-embed-counter` | Embed blocks (Add → Embed), one block per embed | `templates: an old template loads with nothing lost` |
| Embed title, description, colour, author, **author icon**, footer, **footer icon**, image, thumbnail, fields + inline | Embed block body — every one has an input | `templates: author + footer icons survive the import`; field-for-field round-trip below |
| `#eb-dropzone`, `#eb-file-input`, `#eb-file-browse`, `#eb-attach-grid` | Attachments block → "Choose files" + file rows with move/duplicate/remove | `390: attachment metadata survives a refresh`, `attachment bytes survive a refresh` |
| Attachment counter and limits (10 files, 100 MiB total, per-file from `/embedbuilder/upload-limit`) | Usage line inside the block, limits fetched at boot, refusals with a reason | `attachments: usage shows count, total and per-file limit`, `the per-file limit comes from upload-limit`, `10 files are kept`, `the 11th is refused with a reason`, `an oversized file is refused` |
| `attachment://` image references | Preview resolves them by filename; payload lists `attachments: [{id, filename}]` | `desktop: preview renders the same payload it would send` (payload includes the attachments array) |

### Role components

| Old control | Where it is now | Proving check |
| --- | --- | --- |
| `#eb-buttons-card`, `#eb-toggle-btn-form`, `#eb-add-btn` | Role buttons block; each button is a collapsible item | `desktop: role-button block exposes every setting` |
| Label, Role, Style (`blurple/gray/green/red`), Emoji | Same four fields, same names | same check |
| `#eb-btn-required`, `#eb-btn-expiry`, `#eb-btn-booster` | **Restrictions** group (collapsed, count badge) + Link URL for the bridge's link style | `desktop: restrictions are one group with a count`; `boosters-only checkbox present` |
| `#eb-panel-exclusive`, `#eb-panel-max`, `#eb-panel-confirm` | Panel row at the top of the block | round-trip panel equality (both suites) |
| `#eb-add-select-btn` + select option fields | Role select block (adds min/max, which the old export hardcoded to 1/1) | `templates: buttons, selects and action menus all arrive`; node round-trip `select_menus[0].max_values === 2` |
| `#eb-action-menus-card`, `#eb-add-action-select-btn` | Action menu block (placeholder, min/max, options with value + Action Set) | `desktop: action menu shows …`, `action menu renders a select in the preview` |
| `#eb-new-action-set-btn` (guild Action Set CRUD), `#eb-portable-sets-banner`, `#eb-import-portable-sets-btn` | In-block Action Set editor (document-local) + **Attach server Action Sets** (read-only import of `/embedbuilder/action-sets`) | Data level: node suite round-trips portable sets (`Action Set is portable (no guild_id)`, `menu binding survives`) and the save route snapshots them. **No browser test for the attach button yet** (the preview DB has no guild sets to attach) — listed as an open item, not claimed |

### Templates, JSON, history

| Old control | Where it is now | Proving check |
| --- | --- | --- |
| `#eb-template-name`, `#eb-save-template-btn` | Templates dialog → Save | `templates: a document saved by the new editor is the old shape` |
| `#eb-template-select`, `#eb-load-template-btn` | Templates dialog → select + Load | `templates: an old template loads with nothing lost` |
| `#eb-delete-template-btn` | Templates dialog → Delete (two-step) | `templates: delete removes the row` |
| `#eb-json-bridge-btn` + `#eb-json-tab-import` | JSON dialog → Import tab (paste **and** upload file) | `json: an unmapped key is reported, not dropped silently` |
| `#eb-json-tab-export-studio`, `#eb-json-*-box` | JSON dialog → Studio JSON (copy + download) | `json: studio export is the old document shape`, `studio export downloads a file` |
| `#eb-json-tab-export-discord` | JSON dialog → Discord payload (copy + download) | `json: Discord payload export carries the action row` |
| `#eb-json-format-btn` | JSON dialog → Format | exercised by import; no separate assertion (formatting is cosmetic and idempotent) |
| `#eb-copy-json-btn` | Developer → Copy payload JSON | clipboard is blocked in the harness; the payload text itself is asserted by `layout: Developer shows the serialized payload` |
| `#eb-undo-btn`, `#eb-redo-btn`, Ctrl+Z / Ctrl+Shift+Z | Overflow menu → Undo / Redo + keyboard | `editing: undo removes the duplicate`, `redo restores it` |
| `#eb-clear-btn` | Developer → Reset this draft (two-step) | `editing: reset asks once before clearing`, `reset clears the draft` |
| `#eb-status` | Status bar (save state, retry) | `desktop: failed save shows an error`, `retry saves the draft` |
| `#eb-send-channel`, `#eb-send-btn` | "Send to" picker kept in the menu (mock); **no send button** | Excluded on purpose: this stage has no send route (owner rule). The target channel still round-trips in the draft — `layout: the target channel picker moved into the menu, not away` |
| Preview pane, `#eb-preview` | Preview pane (same pane, same payload source) | `preview renders the same payload it would send` |

## 3. Round-trip proof — old template → new editor → save → old editor

Two independent proofs, because the risk is data, not pixels:

1. **Data** — `node scripts/test_nero_legacy.js` builds the document the old
   editor writes (content, embed with author/footer icons and fields, two
   buttons incl. required role + expiry, select with `max_values: 2`, panel
   config, action menu + portable Action Set), converts it to blocks, converts
   it back, and deep-compares a canonical form. It also asserts the **second**
   round-trip is identical (no drift), that unknown keys/attachments/dead Action
   Set references are reported, and that the 10-embed / 25-button caps are
   enforced *and* reported.
2. **Through the real endpoints** — in `test_preview.py`, `parity_suite` saves
   the same document with `POST /api/embedbuilder/template/save` (the old page's
   own route), loads it through the new Templates dialog, opens it, saves it
   back under a new name, then `GET`s both rows and compares them field by
   field (`canon_legacy`). Checks:
   `templates: an old template loads with nothing lost`,
   `templates: author + footer icons survive the import`,
   `templates: a document saved by the new editor is the old shape`,
   `templates: old → new → save is field-for-field equal`.

The old page can open what the new one saves: the row is the same
`{content, embeds, buttons, select_menus, panel_config, action_select_menus,
action_sets}` object, stored by the same route, with Action Sets embedded as
portable snapshots (no `guild_id`).

## 4. Storage — what V2 needs (and does not get)

V2 documents are **not** written to `embed_templates`. The table's `data` column
is the classic document the old page reads; a V2 component tree in there would
be a row the old page cannot open. In the Templates dialog V2 shows that reason
and disables Save (`v2: saving V2 into embed_templates is refused with the
storage reason`, `v2: the Save button is disabled in V2`). V2 still exports as
studio JSON and still persists as a local draft (`v2: studio JSON still exports`).

To store V2 server-side it needs one of:

- a new table (`embed_templates_v2(guild_id, name, data)`), or
- a `format` column on `embed_templates` (`'classic' | 'v2'`) plus a reader that
  picks the right shape,

and a decision about how the old page lists or ignores V2 rows. That is a
schema change, which this stage is explicitly not allowed to make.

## 5. Before / after

| | File |
| --- | --- |
| Before, 1440 (round 1, kept from commit `730e79c`) | `screenshots/round1/01-desktop-classic-editor.png` |
| After, 1440 | `screenshots/23-round2-desktop-editor.png` |
| Before, 390 (round 1, kept from commit `730e79c`) | `screenshots/round1/08-390-01-edit.png` |
| After, 390 | `screenshots/25-round2-390-editor.png` |
| Add menu (390) | `screenshots/24-round2-390-add-menu.png` |
| Templates dialog | `screenshots/21-round2-desktop-templates.png` |
| JSON dialog | `screenshots/22-round2-desktop-json.png` |
| Developer payload | `screenshots/20-round2-desktop-developer.png` |

## 6. Must be removed before this is merged

The preview build exists so the owner can review this without Discord OAuth.
None of it is part of the feature:

1. `dashboard/templates/base.html` — the `MESSAGE EDITOR` sidebar entry
   (and its `preview` pill).
2. `dashboard/app.py` — the `/embed-builder/preview` route inside
   `if os.getenv("NERO_PREVIEW_BUILD") == "1":`, and `inject_preview_build()`.
3. `scripts/run_preview_server.py` — the whole launcher, in particular
   `install_preview_session(app)` (the auto-session hook; it is the only reason
   any page opens without a login).
4. `prototype/nero-editor/tests/test_preview.py` — the nav-entry / anonymous
   shell checks (`shell: the preview build adds a 'Message Editor' nav entry`,
   `shell: the preview route does not exist without the flag`), and the
   `NERO_PREVIEW_BUILD` references in `docs/`.

When the editor replaces `/embed-builder`, the route must move behind
`require_page("embedbuilder")` like the page it replaces.

## 7. Open items (honest list)

- **Attach server Action Sets** has no browser check (nothing to attach in the
  preview DB); the data path (portable snapshots in a template) *is* tested.
- Guild-level Action Set **create/edit/delete** is not reimplemented: the new
  editor imports sets read-only and keeps its own in the document. The old
  page's manager still exists at `/embed-builder`; porting it is a follow-up
  that writes to the `action_sets` table and needs its own permission review.
- The **Format** button in the JSON import tab is exercised but has no dedicated
  assertion (it is a pure pretty-printer).
- Clipboard **Copy** buttons cannot be asserted in the harness (clipboard
  permission is denied); their content is asserted from the text box instead.
