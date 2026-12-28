# Nero message editor — audit + interactive prototype

Status: **prototype only, awaiting approval.** Nothing is merged, deployed or
opened as a pull request. The old editor (`/embed-builder`), its template,
`embed-composer.js` and every backend route are **unchanged**; the prototype is
not in the navigation and writes nothing to the database.

Recorded tree: `main` at `3426c8fa2c76b075e86a48455ae0651514666a05`
(branch `arena/c13682d3-nilive-bot`, branched from that commit).
`git status` before the work: clean; after it: only the new directories
`prototype/` and `docs/nero-editor*/`.

## What is in this folder

| Path | What it is |
| --- | --- |
| `docs/nero-editor-audit/01-parity.md` | Old `/embed-builder` UI → API → Discord parity table |
| `docs/nero-editor-audit/02-module-reuse.md` | Reuse/replace decision for every `dashboard/static/js/embed/*` module |
| `docs/nero-editor-audit/03-document-model.md` | Classic vs Components V2, one envelope, extension of `model.js` |
| `docs/nero-editor-audit/04-known-traps.md` | The traps, verified on this HEAD, with file:line evidence |
| `docs/nero-editor/screenshots/` | 1440 / 390 / 320 screenshots from the acceptance run |
| `prototype/nero-editor/` | The prototype: static page, mock data, IndexedDB drafts, tests |

## Run it

```bash
python prototype/nero-editor/serve.py --port 8123
# → http://localhost:8123/prototype/nero-editor/index.html
```

No Flask, no bot token, no database, no network calls. The page loads the
repository's real `dashboard/static/js/embed/discord-markdown.js` (unchanged)
from the repo root, which is why the server is rooted at the repository.

### Open it on your phone

Same Wi-Fi:

1. `python prototype/nero-editor/serve.py --port 8123 --host 0.0.0.0`
2. Find the computer's LAN address (`ip addr` / `ipconfig`).
3. On the phone: `http://<that-ip>:8123/prototype/nero-editor/index.html`

Arena live preview: the local server started for this session is bound to
`0.0.0.0:8123`; the session's preview URL serves the same page
(`https://8123-<sandbox>.e2b.app/prototype/nero-editor/index.html`). The page
uses only relative URLs, so it works behind that proxy unchanged.

Phone behaviour to look for: **Edit/Preview** tabs under the toolbar (one pane
at a time), the tab's scroll position is restored when you come back, and the
block you had open stays open. The header scrolls away so the tabs are always
reachable.

## What the prototype does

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
- **Draft autosave per (server, format)**, including attachment bytes; the
  status bar names the failure and offers **Retry save**.
- **Copy Classic to V2** creates a *new* draft and lists what changes and what
  is lost; the Classic draft is untouched (asserted).

## Prototype acceptance tests

```bash
python -m venv .venv && . .venv/bin/activate
pip install playwright
python -m playwright install chromium          # skipped in this sandbox, see below

CHROMIUM_EXECUTABLE=/path/to/chromium \
  python prototype/nero-editor/tests/test_prototype.py
```

Exact command used here (this sandbox has no browser; see the note below):

```bash
LD_LIBRARY_PATH=/tmp/nssstub .venv/bin/python prototype/nero-editor/tests/test_prototype.py
# 56 passed, 0 failed   — exit 0, ~45 s
```

The run covers 1440×1000, 390×844 and 320×720: load, inline edit → payload,
move up/down, tab switch with scroll retention, refresh with text **and**
attachment bytes restored, 40-component fixture, validation over 40, Classic →
V2 copy, save failure + retry, and `scrollWidth <= innerWidth` in both panes at
every width.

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
python scripts/run_python_tests.py -j 4 --timeout 300     # full Python suite
npm test                                                  # JS harnesses
```

Results recorded on this tree (details and deviations below):

- **Python suite** — command as above, exit code **1**:

  ```
  199 files | skipped 2 | passed 178 | known failing 17 | NEW failing 2 | remaining 0
    NEW fail: tests/test_command_groups.py
    NEW fail: tests/test_supervisor_start_sh.py
  ```

- **`npm test`** (with `.venv` active, jsdom installed) — exit code **1**:
  `40 harness(es), 1 failure(s): scripts/test_dashboard_streak_prestige_mvp.js`,
  which `docs/TESTING.md` lists as failing on `main` already.

Both "NEW" Python failures are environment, not product or prototype failures:

- `tests/test_supervisor_start_sh.py` **passes alone** (6 tests OK; exit 0) and
  through the runner with `-j 1`; it only failed under `-j 4`, i.e. a
  parallel-execution flake while it drives real `start.sh` subprocesses.
- `tests/test_command_groups.py` needs a real history (`git show d8402387…`)
  and this clone has exactly one commit, so the object does not exist. The
  failure reproduces alone and is documented as a requirement in
  `docs/TESTING.md`. No test file was edited; the work adds only new
  `prototype/` and `docs/` paths.

The remaining 17 failures are the files marked `known` in
`scripts/test_expectations.txt` (same set `docs/TESTING.md` records for
`main`). No test file was edited and no existing file changed.

## Screenshots

| File | Shows |
| --- | --- |
| `01-desktop-classic-editor.png` | 1440: classic draft, text block open, preview from payload |
| `02-desktop-role-buttons.png` | 1440: role-button block with every setting + panel modes |
| `03-desktop-action-menu.png` | 1440: Action Menu options and Action Sets |
| `04-desktop-v2-40-components.png` | 1440: 40-component V2 fixture, 40/40 budget |
| `05-desktop-v2-nested-edit.png` | 1440: editing a nested section inside a container |
| `06-desktop-copy-losses.png` | 1440: Classic → V2 dialog (changes + losses) |
| `07-desktop-save-error.png` | 1000: save failure shown with Retry |
| `08-390-01-edit.png` / `-02-preview.png` / `-03-refresh-attachment.png` | 390: tabs, preview, attachment after refresh |
| `09-320-*.png` | 320: same three checks at the narrowest width |

The headless container has **no emoji font**, so emoji glyphs render as
boxes in the screenshots; the payload and layout are unaffected.

## What is *not* verified (honest list)

1. **Discord acceptance of the V2 payload.** Nothing was sent. The payload
   follows the documented component ids for Container/Section/TextDisplay/
   MediaGallery/Separator/ActionRow, but **Collapsible's type number, label
   field and collapse semantics are an assumption** (`doc.js` `T.COLLAPSIBLE`),
   and no live Discord call validated the tree.
2. **Overflow select** is not modelled (no public component table was
   consulted; discord.py 2.7.1 has neither Collapsible nor Overflow).
3. **Custom-id rewrite for V2** is designed (keep the post-send PATCH away
   from the tree) but not implemented — there is no send path.
4. **Attachment upload to Discord** is not exercised; the prototype only
   persists bytes locally.
5. **Undo/redo, template CRUD, JSON import, emoji/mention pickers** are not in
   the prototype (listed as out of scope in the parity table).
6. **A11y and phone checks** are automated only for the tested paths
   (tabs, scroll, overflow); no screen-reader or real-device pass was run.
7. **The old editor's phone defect** is verified by code inspection at HEAD;
   the originally cited commit `c8afe31` is not present in this clone.
8. **Production performance** of a 40-component document in the real v2 page
   was not measured; the prototype is a static page.

## Next step

Stage B stops here. Production integration (send route with raw REST JSON for
V2, per-message error handling in `restore_views`, `allowed_mentions`,
`normalize_template_doc` discriminator, reusing `drafts.js`+`asset-store.js`)
is a separate task and needs explicit approval.
