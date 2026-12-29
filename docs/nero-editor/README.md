# Nero message editor — audit + preview build

Status: **preview build, awaiting approval.** Round 6 fixes the reported data
loss (see `06-round6-templates.md`): a template loaded and saved without edits
comes back byte for byte, and a row that cannot be written back exactly offers
`Save as new` instead of replacing it. Nothing is merged, deployed or
opened as a pull request. The old editor (`/embed-builder`), its template,
`embed-composer.js` and every backend route are **unchanged**; `base.html`,
the login page and every production route are **unchanged** too. The new page
is reachable by URL only (it is not in the navigation), it sends nothing and
it writes no database rows.

No login is needed anywhere in the preview environment — Discord OAuth cannot
complete on a review box (discord.com refuses the connection), so the launcher
makes the whole dashboard reachable:

- the launcher adds a preview-only `before_request` hook **to the app object it
  starts** (never in `dashboard/`): any request without a session gets one, as
  a fixed "Preview reviewer" with a seeded manual `owner` grant in the seeded
  preview guild. `/`, `/members`, `/embed-builder`, the editor — everything
  just opens;
- the editor route is **only registered when `NERO_PREVIEW_BUILD=1`** (the
  launcher sets it) and has no `@require_page`, so `/embed-builder/preview`
  works even if a session is somehow missing. Without the flag the route does
  not exist at all, which keeps the dashboard's "every page is behind a
  permission check" invariant (the route audit in
  `tests/test_dashboard_developer_gate.py` walks `url_map` and is right to
  demand it — that test passes unchanged);
- **where to find it:** with the flag on, the sidebar shows a second Manage
  entry under "Embed Builder" — `MESSAGE EDITOR` with a `preview` tag —
  pointing at `/embed-builder/preview`. It is one extra `{% if %}` in
  `base.html` next to the route's own flag, so a normal deployment renders the
  identical sidebar and links nowhere new;
- none of the real guards were touched. The suite proves it in a clean
  subprocess: the same app imported **without** the launcher's hook still
  sends `/`, `/embed-builder` and `/members` to `/login`.

Before this editor becomes the real `/embed-builder`, the route goes back
behind `require_page("embedbuilder")` or is removed, and the preview hook
stays out of the deployment — see "Next step".

## Must be removed before this is merged

The preview build is scaffolding, not the feature. These four are the complete
list; `02-round2-parity.md` §6 repeats it next to the parity table:

1. `dashboard/templates/base.html` — the `MESSAGE EDITOR` sidebar entry and its
   `preview` pill.
2. `dashboard/app.py` — the `/embed-builder/preview` route under
   `NERO_PREVIEW_BUILD`, and `inject_preview_build()`.
3. `scripts/run_preview_server.py` — the launcher, above all
   `install_preview_session(app)`, the only reason pages open without a login.
   **Round 7 removed all four in the Draft PR branch**
   (`nero-editor-draft-pr`, PR #200, see `07-round7-owner-notes.md` §6),
   together with the mock guild/roles/channels data and `editor-fixtures.js`;
   the copy's route is a normal page behind `require_page("embedbuilder")` and
   its roles come from `/api/guild/roles`.
4. `prototype/nero-editor/tests/test_preview.py` — the nav-entry and
   "no route without the flag" checks (they test the scaffold), plus the
   `NERO_PREVIEW_BUILD` mentions in these docs.

Recorded tree: `main` at `3426c8fa2c76b075e86a48455ae0651514666a05`
(branch `arena/c13682d3-nilive-bot`, branched from that commit), plus
`b9ce969` (audit + standalone prototype) and the commit that follows it
(this preview build). `git status` was clean before that commit; the paths it
adds are listed below.

## The shared save route (review round)

`POST /api/embedbuilder/template/save` serves **both** editors, so its default
is the old editor's: byte-for-byte what `main` stores. The new editor opts into
its own contract with an explicit header (`X-Nero-Editor: 1`), which adds keys
preserved from the row that save replaces — never keys read from the request —
on top of the same server normalisation. `tests/fixtures/
embedbuilder_rows_from_main.json` is what `main` stored for six old-editor
bodies, captured by running them against a worktree of `main`;
`tests/test_embedbuilder_old_editor_diff.py` re-runs them here and compares the
stored text. Full reasoning: `08-template-save-contract.md`.

## What is in this folder

| Path | What it is |
| --- | --- |
| `docs/nero-editor/02-round2-parity.md` | Round 2: control-by-control parity table, round-trip proof, layout change, must-remove list |
| `docs/nero-editor/03-round3-space.md` | Round 3: the one panel system, phone writing mode, autosizing, summaries, long labels, the Action Sets manager, geometry results |
| `docs/nero-editor/04-round4-safety.md` | Round 4: the five-entry menu + Dev panel, the workspace bar, honest save/offline/session wording, two-tab conflict, the restorable copy, preview interactions, the three bugs found on the way |
| `docs/nero-editor/05-round5-save.md` | Round 5: Save as a named template (Ctrl+S, overwrite guard, V2 refusal), several named drafts, one "Button does" choice, the one-line problems strip, sticky parent headers, the phone bar |
| `docs/nero-editor/06-round6-templates.md` | Round 6: templates must survive — every key carried through load → save (unknown ones too), title URL / author URL / timestamp inputs, the lossless round-trip guard + `Save as new`, the row kept before an overwrite, binding across a reload, field-by-field row tests and the read-only audit script |
| `docs/nero-editor/07-round7-owner-notes.md` | Round 7: starter messages, the Add → Embed fix (a sticky head and a skipped smooth scroll), the owner's confirmation wording, attachments proved with real files, the phone walk and the Draft PR without the preview scaffold |
| `docs/nero-editor/08-template-save-contract.md` | Review round: the shared template-save route — the old editor's contract by default, the new editor's behind `X-Nero-Editor: 1`, preserved keys taken from the replaced row, `sanitize_template_action_sets` back to `main`'s version with its two callers, and the differential fixtures captured from `main` |
| `docs/nero-editor/09-parity-table.md` | The old page, control by control: all 103 `eb-*` controls and every `embed-composer.js` behaviour, each with where it lives in the new editor and the check that proves it — `missing` where nothing proves it (81 of 122 rows proven) |
| `docs/nero-editor-audit/01-parity.md` | Old `/embed-builder` UI → API → Discord parity table |
| `docs/nero-editor-audit/02-module-reuse.md` | Reuse/replace decision for every `dashboard/static/js/embed/*` module |
| `docs/nero-editor-audit/03-document-model.md` | Classic vs Components V2, one envelope, extension of `model.js` |
| `docs/nero-editor-audit/04-known-traps.md` | The traps, verified on this HEAD, with file:line evidence |
| `docs/nero-editor/screenshots/` | 1440 / 390 / 320 screenshots from the acceptance run, taken inside the dashboard |
| `prototype/nero-editor/tests/` | The Playwright acceptance suite (+ its `pixel.png` fixture) |

The editor itself lives in the dashboard now — it is a real page, not a
standalone file:

| Path | What it is |
| --- | --- |
| `dashboard/templates/manage/embed_builder_preview.html` | The page: mount point, page-module declaration, editor markup in a `<template>` |
| `dashboard/static/js/embed/nero/editor-doc.js` | Document model, block types, serialization, validation, Classic→V2 |
| `dashboard/static/js/embed/nero/editor-legacy.js` | The bridge between blocks and the old `embed_templates` document (templates, studio JSON, Discord payload import) |
| `dashboard/static/js/embed/nero/editor-fixtures.js` | The mock fixtures (classic, role buttons, action menus, nested 40, …) |
| `dashboard/static/js/embed/nero/editor-preview.js` | Renders **only** the serialized payload |
| `dashboard/static/js/embed/nero/editor-panel.js` | The one floating-panel system: popovers on a desktop, sheets on a phone, geometry only |
| `dashboard/static/js/embed/nero/editor-draft.js` | IndexedDB drafts: per (guild, format), attachment bytes included |
| `dashboard/static/js/embed/nero/editor-app.js` | Page module: mounts the editor into a shadow root, `init`/`destroy` |
| `dashboard/static/css/nero-editor.css` | The editor's own sheet, loaded **inside** that shadow root |
| `scripts/run_preview_server.py` | Local launcher: throw-away DB + the project's env-gated review login |

## Run it

```bash
python scripts/run_preview_server.py --port 8111
# dashboard: http://127.0.0.1:8111/
# editor:    http://127.0.0.1:8111/embed-builder/preview
#            (or: sidebar → Manage → "MESSAGE EDITOR  preview")
```

No login step, no account, no Discord OAuth, no cookie to arrange. The
launcher gives the app the environment it refuses to boot without
(`DATABASE_PATH` at a **temp** SQLite file, `SECRET_KEY`/`OWNER_ID`, real
credentials stripped), seeds one guild + one manual owner grant, calls
`init_db()`, installs the preview session hook, and starts the unmodified
Flask app. It also sets `NERO_PREVIEW_BUILD=1` for the editor route (off by
default; see the access note above). It deliberately does **not** enable the
dashboard's local review login (`DASHBOARD_DEMO_LOGIN` stays off, so
`/demo-login` is a 404).

Running the page inside your own dashboard instead: start it with
`NERO_PREVIEW_BUILD=1` in the environment and open
`/embed-builder/preview` after your normal login — it then uses your real
guild id and name.

Without a session the page renders a fixed preview guild
(`Nero Preview Server`, id `900000000000000003`) and a "Preview reviewer /
Guest" identity so the real sidebar, topbar and draft namespace still work;
it reads no database row in that case. If you do visit it inside a normal
signed-in dashboard session, it uses your guild id and name instead. The route
reads no query string and writes nothing.

### Open it on your phone

Same Wi-Fi:

1. `python scripts/run_preview_server.py --port 8111 --host 0.0.0.0`
2. Find the computer's LAN address (`ip addr` / `ipconfig`).
3. On the phone: `http://<that-ip>:8111/embed-builder/preview` — that is it.

Arena live preview: the server started for this session is bound to
`0.0.0.0:8111`, so the session's preview URL serves the same page
(`https://8111-<sandbox>.e2b.app/embed-builder/preview`). No cookie, no
`/demo-login`, nothing to sign in to.

Phone behaviour to look for: **one compact bar** (mark, Classic/V2, `+ Add`,
`⋯`), **Edit/Preview** tabs under it (one pane at a time), the tab's scroll
position restored when you come back, and the block you had open still open.
The editor header scrolls away on phones; the tabs stick directly under the
dashboard's own topbar, and the menus open above them. Below the tabs the
workspace bar gives `Server` and `Send to` a full line each (no clipped
names), then `Undo` `Redo` `Save` `Send`; the problems pill sits above both
panes.

## Why it looks like it belongs (and why that is safe)

- The page extends `base.html`, so the sidebar, topbar, command palette, CSRF
  token, guild badge and theme are the real ones. Only the content area is the
  editor's, edge to edge (`#content-area:has(> #nero-editor) { padding: 0 }`).
- The editor's markup and CSS are contained in a **shadow root**
  (`editor-app.js` clones `<template id="nero-editor-shell">` and appends
  `nero-editor.css`). The editor ships its own tokens and element rules (`*`,
  `h1`, `.btn`, `.field`); without that boundary, previewing it would restyle
  the dashboard around it. The suite asserts the sheet never appears in the
  dashboard document.
- The dashboard topbar's measured height is published to the host as
  `--ne-topbar-h`, so the editor's sticky header, phone tabs and sticky
  preview stop just below it instead of sliding underneath.
- Mounting goes through `nav-lifecycle.js` (`data-page-module` +
  `data-page-script`), the same mechanism `message_builder.html` and
  `shopdesigner.html` use, so htmx navigation mounts and destroys the page
  properly. `destroy()` removes every listener, timer and object URL and
  empties the shadow root.
- Containment is a preview-stage decision. Production integration inlines the
  same markup and sheet behind the same page module with a scoped selector
  prefix (see "Next step").

## What the preview build does

- **Desktop:** one list of blocks edited inline + one sticky preview. No third
  column, no inspector.
- **Blocks collapsed by default**, each with a one-line summary; expand in
  place. Containers and collapsibles nest, with their parent always visible.
- **Move up/down on every block**, including nested ones.
- **Classic and Components V2 are separate drafts** per server. V2 has
  Container, Section, Text, Media Gallery, Separator, buttons, selects and
  Collapsible.
- **Role-buttons fixture**: label, role, style, emoji, required role,
  boosters-only, expiry, plus panel mode / max roles / confirmation.
- **Action Menu fixture**: placeholder, options (label, description, emoji,
  Action Set, value) and the Action Sets themselves (name, message, public
  reply, allow role mentions).
- **40-component nested fixture**, navigable: 3 containers + a collapsible,
  exactly 40 serialized components, 495 characters of text.
- **Preview renders the serialized payload** (the same JSON a send route would
  post), labelled *Approximate*; the pane footer exposes the JSON.
- **Limits enforced**: 40 components, 4000 text characters, 10 top-level
  components, legal nesting, plus the classic limits (2000 content, 10 embeds,
  6000 embed characters, 5 rows, 25 buttons, 25 options, 10 attachments).
- **Draft autosave per (guild, format)** — your session guild when signed in,
  the fixed preview guild otherwise — including attachment bytes;
  the status bar names the failure and offers **Retry save**.
- **Copy Classic to V2** creates a *new* draft and lists what changes and what
  is lost; the Classic draft is untouched (asserted).
- **Templates** use the old page's own routes and rows: save / load / delete
  through `/api/embedbuilder/template*`, with buttons, selects, panel config,
  action menus and portable Action Sets. A template saved in either editor
  opens in the other, field for field (asserted both ways).
- **JSON** is the old bridge plus file I/O: paste or upload, import studio JSON
  or a Discord message payload, and it **lists every value it could not map**
  instead of dropping it. Studio JSON and the Discord payload export with copy
  and download.
- **Attachments** enforce the old limits (10 files, 100 MiB total, per-file from
  `/api/embedbuilder/upload-limit`) and say why a file was refused.
- **Undo/redo** (menu + `Ctrl+Z` / `Ctrl+Shift+Z`), **duplicate** for blocks and
  items, a **formatting toolbar** that acts on the focused field, and mention /
  emoji pickers (unicode, server emoji, app emoji, raw `<:name:id>`).
- **One picker system** (`editor-panel.js`) for `+ Add`, `⋯`, emoji and mention:
  a popover anchored to its button on a desktop (no backdrop, never over the
  field being written), a bottom sheet capped at 45% of the *visual* viewport on
  a phone, with the field scrolled clear of it. Closes on an outside tap,
  Escape or Back. Insertion goes to the saved caret, the emoji picker stays
  open for several picks, and a phone never raises the keyboard for its search
  box.
- **Writing mode on a phone:** while a field has focus the heading, the budget
  counters, the status bar and the Edit/Preview tabs step aside, a thin format
  bar sits at the keyboard edge, and a character count rides beside the field.
  Leaving the field restores all of it without moving the text.
- **Text areas grow with the message** (no inner scroll for short and medium
  messages); **collapsed rows summarise the first line** with `dir="auto"`, so
  an Arabic row is not truncated from the wrong side; long labels (selects,
  role and channel names, buttons) wrap or ellipsise with the full text in a
  `title`.
- **Action Sets manager** against the old page's own API: create, edit and
  delete server rows, with live usage counts and a two-tap delete that sends
  `force` when a set is still referenced.

## Preview acceptance tests

```bash
python -m venv .venv && . .venv/bin/activate
pip install playwright
python -m playwright install chromium          # skipped in this sandbox, see below

CHROMIUM_EXECUTABLE=/path/to/chromium \
  LD_LIBRARY_PATH=/tmp/nssstub \
  python prototype/nero-editor/tests/test_preview.py
```

The suite starts `scripts/run_preview_server.py` itself on
`NERO_PREVIEW_PORT` (default 8137) with no cookies in any context, so every
check runs as a signed-out visitor. It checks, at 1440 / 390 / 320:

- **shell:** opens with **no session at all** (no redirect); so do `/`,
  `/members` and the old `/embed-builder`; `/demo-login` is 404; and a plain
  `dashboard.app` imported without the launcher's hook still redirects all
  three to `/login` (clean subprocess); topbar title; sidebar present; editor
  mounted with no `data-page-error`; shadow root present; the editor sheet
  absent from `document.styleSheets`; published topbar height matches the real
  one; no script errors; the draft is keyed by the preview guild; the sidebar
  entry exists, points at the route, and opens the editor through htmx with no
  full reload; without the flag neither the route nor the entry exists;
- **desktop:** load, inline edit → payload, move up/down, Action Menu
  settings, 40-component V2 fixture (40/40 components, 0 issues, `flags`
  32768, blocks collapsed), nested edit, validation over 40, Classic → V2 copy
  with losses and an untouched Classic draft, save failure + Retry;
- **390/320:** one pane at a time, tab switch keeps scroll and the open block,
  refresh restores text **and** attachment bytes, no horizontal overflow;
- **round 2 parity:** one compact header bar, no explanatory hints, one grouped
  Add menu, developer menu closed by default, payload off-screen; an old
  template saved through the old route loads with nothing lost and saves back
  field-for-field; JSON import reports unmapped keys; attachments cap and
  per-file refusal; undo/redo, duplicate, reset (two-step), emoji and mention
  insertion; V2 refuses `embed_templates` with its storage reason; phone header
  is one row. Full table: `docs/nero-editor/02-round2-parity.md`.
- **round 3 space and interaction:** at 1440x800, 390x740, 390x420 and
  320x640, for each of the four pickers and each text field type, the focused
  field's rectangle intersects neither the panel nor any fixed bar, and the
  caret line is on screen and over no panel; the phone sheet never exceeds 45%
  of the screen; no picker is a modal with a backdrop; emoji stays open for
  several picks and Back closes it; writing mode hides the chrome and restores
  it in place; six lines grow the field instead of scrolling it; a collapsed
  row keeps its first line; long Arabic labels stay reachable with no
  horizontal scroll; the Action Sets manager creates, edits and deletes through
  the API. Full table and geometry results: `docs/nero-editor/03-round3-space.md`.
* **Round 4** — the `⋯` menu holds five entries (templates, import/export,
  server-wide Action Sets, Copy Classic to V2, Reset last and two-tap), the
  developer tools moved behind `Dev`, and the server/channel/undo/redo line is
  visible above the blocks next to a disabled `Send`. The footer says
  `Saved on this device`, shows `Offline` when the network is gone, names an
  expired session and never claims a server write; a second tab on the same
  draft raises a dialog instead of overwriting; one restorable copy survives a
  fixture swap or Reset. Preview buttons answer with a `Preview` card (role,
  select, action menu, link, collapsible, spoiler) and an `Edit this` jump —
  no click sends, navigates or reloads. Details and the three bugs found on the
  way: `docs/nero-editor/04-round4-safety.md`.

Exact command used here (this sandbox has no browser; see the note below):

```bash
LD_LIBRARY_PATH=/tmp/nssstub .venv/bin/python prototype/nero-editor/tests/test_preview.py
# 311 passed, 0 failed   — exit 0, ~3.5 min (rounds 3–4 add four viewports
#                          and the preview-interaction checks)
```

One implementation detail the shell forced: Playwright's
`page.wait_for_function` compiles its predicate with `eval()`, which the
dashboard's CSP blocks (no `'unsafe-eval'`). The suite polls with
`page.evaluate` instead (`wait_expr()`), and the editor itself is written
without `eval`/`new Function` for the same reason.

### Browser note (this sandbox only)

The sandbox has no browser and the Playwright CDN is unreachable here, so the
run used:

- Chromium from the `@sparticuz/chromium` npm package (extracted to `/tmp/chromium`);
- three stub shared objects (`libnspr4`, `libnss3`, `libnssutil3`) exporting the
  43 NSS/PR symbols Chromium links against, because the image ships without
  NSS (`LD_LIBRARY_PATH=/tmp/nssstub`).

That is an environment workaround, not a project dependency: the test file
needs only `CHROMIUM_EXECUTABLE` and a real Chromium. Nothing was added to
`requirements*.txt` or `package.json`.

## Existing repository tests (unchanged by this work)

```bash
PATH="$PWD/.venv/bin:$PATH" .venv/bin/python scripts/run_python_tests.py -j 4 --timeout 300
PATH="$PWD/.venv/bin:$PATH" npm test
```

Results recorded on this tree (details and deviations below):

- **Python suite** — command as above, exit code **1**:

  ```
  199 files | skipped 2 | passed 178 | known failing 17 | NEW failing 2 | remaining 0
    NEW fail: tests/test_command_groups.py
    NEW fail: tests/test_supervisor_start_sh.py
  ```

- **`npm test`** (with `.venv` active, jsdom installed) — exit code **1**:
  `41 harness(es), 1 failure(s): scripts/test_dashboard_streak_prestige_mvp.js`,
  which `docs/TESTING.md` lists as failing on `main` already. That harness set
  includes the round-2 bridge (`scripts/test_nero_legacy.js`, 71 checks) and the
  round-6 row-by-row round trip (`scripts/test_nero_roundtrip.js`, 80 checks);
  `tests/test_template_rows.py` (5 checks) covers the server contract, and
  `scripts/audit_template_roundtrip.py` is the read-only audit of a real
  database copy.

Both "NEW" Python failures are environment, not product or preview failures,
and both behave exactly as they did before this work:

- `tests/test_supervisor_start_sh.py` **passes alone in 9.2 s** (6 tests, exit 0)
  when the venv is on `PATH`; it shells out to `python3` for `start.sh`, and
  `/usr/bin/python3` here has no `python-dotenv` (the failure text is
  `ModuleNotFoundError: No module named 'dotenv'`). Under `-j 4` it also
  flakes — it drives real `start.sh` subprocesses.
- `tests/test_command_groups.py` needs a real history (`git show d8402387…`)
  and this clone has one commit, so the object does not exist. The failure
  reproduces alone and is documented as a requirement in `docs/TESTING.md`.

Running the runner with the bare `/usr/bin/python` makes *every* pytest-style
file report "No module named pytest" and makes `start.sh` tests fail on
`dotenv` — put the venv first on `PATH`, as above.

No test file was edited to pass, and no existing page, template, module or
route changed behaviour: the work adds one route, one template, one stylesheet,
five editor modules, one dev script and the tests/screenshots.

## Screenshots

All of them are the real page inside the dashboard shell (sidebar + topbar).

| File | Shows |
| --- | --- |
| `10-inapp-shell.png` | 1440: the empty editor in the shell, topbar/sticky offsets |
| `11-sidebar-entry.png` | the sidebar in preview mode: "MESSAGE EDITOR preview" under "Embed Builder" |
| `01-desktop-classic-editor.png` | 1440: classic draft, text block open, preview from payload |
| `02-desktop-role-buttons.png` | 1440: role-button block with every setting + panel modes |
| `03-desktop-action-menu.png` | 1440: Action Menu options and Action Sets |
| `04-desktop-v2-40-components.png` | 1440: 40-component V2 fixture, 40/40 budget |
| `05-desktop-v2-nested-edit.png` | 1440: editing a nested section inside a container |
| `06-desktop-copy-losses.png` | 1440: Classic → V2 dialog (changes + losses) |
| `07-desktop-save-error.png` | 1000: save failure shown with Retry |
| `08-390-01-edit.png` / `-02-preview.png` / `-03-refresh-attachment.png` | 390: tabs, preview, attachment after refresh |
| `09-320-*.png` | 320: same three checks at the narrowest width |
| `20-round2-desktop-developer.png` | 1440: the payload behind Developer |
| `21-round2-desktop-templates.png` | 1440: the Templates dialog (old rows) |
| `22-round2-desktop-json.png` | 1440: the JSON dialog, import report |
| `23-round2-desktop-editor.png` | 1440: the round-2 layout (after) |
| `24-round2-390-add-menu.png` | 390: the grouped `+ Add` menu |
| `25-round2-390-editor.png` | 390: the compact bar (after) |
| `26-r3-<size>-field-focused.png` | the field being written, picker still closed (before) |
| `27-r3-<size>-emoji-open.png` | the same frame with the emoji picker open (after) |
| `30-r4-320-more-menu.png` | 320: the five-entry `⋯` menu, danger entry last, nothing clipped |
| `31-r4-desktop-restore.png` | 1440: `Restore previous draft` after the draft was replaced |
| `32-r4-two-tabs.png` | 1440: the two-tab conflict dialog — neither copy was overwritten |
| `33-r4-preview-role-button.png` | 1440: a preview click answering with the simulated role + `Edit this` |
| `34-r4-preview-link.png` | 1440: a link button showing its URL instead of opening it |
| `40-r5-save-1440.png` | 1440: Save in the workspace bar, the footer naming the saved template |
| `41-r5-save-v2-1440.png` | 1440: V2 — Save disabled, the storage reason on the button and in the footer |
| `42-r5-drafts-1440.png` | 1440: the Drafts dialog — several named drafts, the open one marked |
| `43-r5-button-does-1440.png` | 1440: `Button does` with only that choice's fields, plus what is kept |
| `44-r5-problems-1440.png` | 1440: the one-line problems pill back to `No problems` |
| `45-r5-nesting-1440.png` | 1440: a parent header pinned over its scrolling children, guide line |
| `46-r5-phone-390.png` / `46-r5-phone-320.png` | 390 / 320: full-width Server and Send to, actions row, problems pill |
| `47-r6-kept-1440.png` | 1440: Title URL / Author URL / Timestamp fields filled from the row, the title drawn as a link, the timestamp beside the footer, `Template “r6 row” · saved` |
| `48-r6-templates-1440.png` | 1440: Templates dialog — `Restore previous` and the kept copy from before the last save |
| `49-r6-phone-390.png` | 390: the same dialog on a phone, actions wrapped inside the card |
| `50-r7-starters-1440.png` | 1440: `New from starter` — three named examples, each with one line of what it makes |
| `51-r7-add-embed-1440.png` | 1440: Add → Embed, with the new block's fields on screen (before the fix: `window.scrollY` stayed 0) |
| `52-r7-v2-embed-disabled-1440.png` | 1440: in V2 the Add menu shows `Embed` disabled — `V2 uses Container instead` |
| `53-r7-confirmation-1440.png` | 1440: the role panel's row reads "Require confirmation before giving or removing roles" |
| `54-r7-attachments-1440.png` | 1440: ten real files attached, the usage line naming all three limits |
| `55-r7-starters-390.png` / `-320.png` | 390 / 320: the starter dialog fits, its Close stays reachable and (at 320) the list scrolls inside the card |

The headless container has **no emoji font**, so emoji glyphs render as
boxes in the screenshots; the payload and layout are unaffected.

## What is *not* verified (honest list)

1. **Discord acceptance of the V2 payload.** Nothing was sent. The payload
   follows the documented component ids for Container/Section/TextDisplay/
   MediaGallery/Separator/ActionRow, but **Collapsible's type number, label
   field and collapse semantics are an assumption** (`editor-doc.js`
   `T.COLLAPSIBLE`), and no live Discord call validated the tree.
2. **Overflow select** is not modelled (no public component table was
   consulted; discord.py 2.7.1 has neither Collapsible nor Overflow).
3. **Custom-id rewrite for V2** is designed (keep the post-send PATCH away
   from the tree) but not implemented — there is no send path.
4. **Action Sets linking to a menu option** is still a copy, not a reference:
   round 3 rebuilds the manager (create/edit/delete with usage counts) but an
   option's Action Set is snapshotted into the draft by "Attach server Action
   Sets". Wiring `action_set_id` through the send path belongs to the send
   stage. See `03-round3-space.md` §7.
5. **V2 templates.** Nothing V2 is written to `embed_templates`; the dialog
   disables Save in V2 and names the storage it would need (new table, or a
   `format` column). Schema changes are out of scope for this stage.
4. **Attachment upload to Discord** is not exercised; the preview only
   persists bytes locally.
5. **The phone keyboard itself.** Headless Chromium has no on-screen keyboard,
   so 390x420 is a *simulated* keyboard viewport. The layout is proven against
   a 420 px tall visual viewport and against `visualViewport` events, but the
   real keyboard, its animation and its effect on `visualViewport` on iOS and
   Android are unverified until the owner opens the preview on a phone.
6. **A11y and phone checks** are automated only for the tested paths
   (tabs, scroll, overflow, focus); no screen-reader or real-device pass was
   run.
7. **Real Discord guild data** is not used: role/channel lists are the mock
   fixtures, clearly labelled. Guild id/name are the session's when signed in,
   otherwise the fixed preview guild (`Nero Preview Server`).
8. **The old editor's phone defect** is verified by code inspection at HEAD;
   the originally cited commit `c8afe31` is not present in this clone.
9. **Two tabs are proven in one browser context** (`BroadcastChannel`); two
   devices, or Safari, were not exercised, and a browser may still evict the
   IndexedDB copy under storage pressure.
10. **The preview's simulation is not Discord.** It reads this draft's panel
   rules and Action Set snapshots; the bot's own hierarchy and permission
   checks are not modelled, and the card says so.
11. **htmx navigation** into and out of the page is exercised only by the page
   module lifecycle (`init`/`destroy` are wired through `nav-lifecycle.js`);
   the click-through path was not scripted.
12. **The template binding survives a reload, the kept copy does not.** The
   draft record remembers which named template the message is saved as (round
   6), but the copy kept before an overwrite is one per template name, in the
   browser that overwrote, and clearing site data loses it
   (`06-round6-templates.md` §5, §10).
13. **Action buttons cannot be sent.** They are stored, validated with a
   warning and previewed, but the send route still needs a real `custom_id`;
   the items in `05-round5-save.md` §9 cover that stage.
14. **The two-row phone bar** fits at 320 with nothing clipped, but whether it
   costs too much vertical room is the owner's phone test to judge.
15. **The lossless guard judges the row, not the message.** Round 6 stops an
   overwrite when the row cannot be written back exactly (Discord's limits, an
   action type the editor cannot edit, an unused Action Set, a `guild_id`).
   It does not decide whether a template is *sensible*; Problems still says
   that, and the row is saved as it is.
16. **The audit script is a check, not a fix.** It needs `node`, reads the
   bridge from this checkout, and only ever reads a copy of the database; a row
   it reports must be edited by hand or saved from the editor under a new name.
17. **The template line hides on a 390 px phone** while the draft
   `Restore previous draft` button is showing — the bar cannot hold both, and
   the Save button's colour still says saved vs unsaved.
18. **The new editor still cannot send**, and the browser suite lives outside
   the Draft PR (it drives the preview launcher). The PR carries the node and
   pytest proof only.
19. **The second prototype was never read.** Its branch
   (`proto/nero-message-editor-audit`) is not on the remote, so round 7 says so
   instead of guessing what it does better.
20. **A starter seeds the first three roles of the server**, which can look
   staff-ish on some servers; the owner swaps them in the editor.

## Next step

Stage B stops here. Production integration (send route with raw REST JSON for
V2, per-message error handling in `restore_views`, `allowed_mentions`,
`normalize_template_doc` discriminator, reusing `drafts.js`+`asset-store.js`,
moving this markup out of the shadow root behind a scoped page class, and
putting `/embed-builder/preview` back behind `require_page("embedbuilder")` or
retiring it) is a separate task and needs explicit approval.
