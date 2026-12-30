# Round 3 — space and interaction

> **Note on this branch.** The round notes below were written on
> `arena/c13682d3-nilive-bot`, which shipped a preview launcher (a throw-away
> database and an automatic reviewer session) so the editor could be reviewed
> without Discord OAuth. This branch removes that launcher; its mentions below
> are history, not what runs here. See `README.md` at the top of this folder.

> Rule for this round: **nothing may hide what I am writing.**
> Branch `arena/c13682d3-nilive-bot`. No merge, no pull request, no deploy, no
> schema change, no send. The old `/embed-builder` template, its scripts and
> every backend route are untouched (`git status` lists no change under
> `dashboard/templates/manage/embedbuilder.html` or `embed-composer.js`).

## 1. What was reproduced before the fix

| Symptom | Measured at HEAD before round 3 |
| --- | --- |
| Emoji and mention were `<dialog showModal>`: a centred box over a dark backdrop | the modal covered the whole message; at 390 the field was behind the backdrop, not merely beside it |
| `+ Add` and `⋯` were absolutely positioned inside the sticky header | inside `.app-header`, which carries `backdrop-filter: blur(14px)`: a `position: fixed` descendant is then positioned against the header, so a "bottom sheet" hung off the top of the screen |
| simulated keyboard viewport 390x420 left almost no room to write | 420 px minus 91 px of fixed chrome left ~1.5 lines of text |
| collapsed multi-line Arabic row | summary was `D.describe()`, which joined every line with a space and then cut at 54 characters: the first line was gone and the visible end was the wrong end |

## 2. One panel system (`editor-panel.js`)

Four surfaces (`+ Add`, `⋯`, emoji, mention) open through one module. It owns
geometry only: no model, no insertion, no caret.

```js
window.NeroPanel.mount(shadowRoot, host)
window.NeroPanel.show(id, { anchor, fieldRect })   // fieldRect is a function
window.NeroPanel.close({ history })  // layout()  current()  isOpen(id)
window.NeroPanel.publishViewport()   // isPhone() -> max-width: 980px
```

* **Desktop — popover.** Anchored to the button that opened it, no backdrop.
  The module measures the panel off-screen, builds candidate bands (between the
  anchor and the focused field, the larger free side of the field, then plain
  below/above), takes the first that is at least 132 px tall, flips and shifts
  inside the viewport, and finally, if the chosen rectangle still touches the
  field, moves to the emptier side and shrinks — a short panel that scrolls
  inside itself is accepted, a panel over the text is not.
* **Phone — sheet.** Bottom sheet, `max-height: max(160, 45% of
  window.visualViewport.height)`, placed above the keyboard (offset from the
  bottom by `innerHeight - (offsetTop + height)`), scrolling inside itself.
  `--ne-sheet-h`, `--ne-panel-h`, `--ne-vv-h`, `--ne-vv-top` and
  `--ne-vv-bottom` are published on the light-DOM host, so CSS can move the
  writing toolbar next to the keyboard.
* **Panels live in a portal.** `mount()` moves every `[data-panel]` into
  `#ne-panel-portal` (`position: fixed; inset: 0; pointer-events: none` inside
  the shadow root). That is what makes `position: fixed` mean the viewport:
  their natural parent, the sticky header, has `backdrop-filter`, which turns
  fixed descendants into children of the header.
* **Closing.** Outside `pointerdown`, Escape (capture), or Back: one history
  entry is pushed per open and popped with `history.back()` on close, with
  `popstate` tearing the panel down and `close({history:false})` used when the
  browser already went back.
* **Never in front of the field.** The field is scrolled clear on open, on
  keyboard resize, and after every insertion. `keepFieldVisible()` scrolls the
  field above the sheet, above the status bar, below the header and below the
  sticky format bar, and settles over three frames because the chrome hides and
  shows in between. Scroll anchoring is turned off on the document root while
  the editor is mounted, otherwise the browser re-adjusts the scroll when the
  writing chrome disappears and the scroll lands short.

### Measured geometry (text block, emoji picker open)

| Viewport | field top..bottom | panel top..bottom | caret line | note |
| --- | --- | --- | --- | --- |
| 1440x800 | 314..418 | 426..792 | 325..346 | popover, 8 px below the field |
| 390x740 | 182..286 | 407..740 | 214..236 | sheet 333 px = 45% |
| 390x420 | 116..220 | 231..420 | 148..170 | sheet 189 px = 45% |
| 320x640 | 178..282 | 352..640 | 210..232 | sheet 288 px = 45% |

No intersection in any row, and none for the other three pickers or the other
field types — that is what the suite asserts for every combination.

## 3. Phone writing mode

While a text field inside `#blocks` has focus on a phone:

* the heading, the budget counters, the status bar and the Edit/Preview tabs are
  hidden (`:host([data-writing])`);
* a thin format bar becomes `position: fixed` at
  `bottom: calc(--ne-vv-bottom + --ne-sheet-h + 8px)` — at the keyboard edge,
  and it steps aside entirely while a picker is open, so the sheet gets the
  room;
* a character count (`#writing-count`) is positioned beside the field and
  updates on input, on caret moves and on resize;
* leaving the field restores everything in place: the scroll is compensated by
  the distance the chrome moved, so the text does not jump (asserted within
  6 px). Writing mode also survives opening a picker: the toolbar and the panel
  count as "still writing", a tap outside or a dialog ends it.

## 4. Fields grow, summaries keep the first line

* Every `textarea` autosizes to `scrollHeight` (68 px minimum, 60% of the
  viewport maximum, then it scrolls). Six lines at 390 fit with no inner
  scroll — asserted.
* `NeroDoc.firstLine()` now feeds `clip()`: a collapsed row shows the **first
  non-empty line**, with markdown marks stripped, plus `dir="auto"` and a
  `title` carrying the whole text. An Arabic row truncates at the left end of
  the line it is actually showing.

## 5. Long labels

* `.block-summary`, `.item-title-text`, `.dc-button` label and
  `.dc-select-placeholder` ellipsise, with `dir="auto"` and the full text in
  `title` (or the select's tooltip: placeholder plus option count).
* `min-width: 0` and `max-width: 100%` on the flex children that hold them, so
  a long Arabic channel name shrinks instead of pushing the row.
* The suite fills a label with a long Arabic string, then checks
  `text-overflow: ellipsis`, a non-empty `title`, and
  `documentElement.scrollWidth - innerWidth <= 0` at 390 and 320.

## 6. Action Sets manager

Rebuilt in the new editor against the API that already exists — no new route,
no schema change, no new table:

| Action | Request |
| --- | --- |
| list with usage | `GET /api/embedbuilder/action-sets` (`in_use_count`, `referencing_message_ids`) |
| create | `POST /api/embedbuilder/action-sets` `{name, actions:[{type,message,public,allow_role_mentions}]}` |
| edit | `PUT /api/embedbuilder/action-sets/<id>` |
| delete | `DELETE /api/embedbuilder/action-sets/<id>` and `?force=1` when the row is still referenced |

Same limits as the old page: a name, at least one action, at most 10 actions,
2000 characters each, `type: send_message`. The list shows "N msgs · used by M
options" (or "unused") with the referencing message ids in the tooltip. Delete
is two taps on the same button — the first arms it with "Confirm" and names what
will be cleared — and sends `force=1` when usage is not zero. The suite creates,
edits and deletes a real row through the API.

## 7. What this round did **not** do

1. **A menu option still snapshots an Action Set instead of referencing it**
   (`action_set_id` belongs to the send stage; no send path exists).
2. **The phone keyboard is simulated.** Headless Chromium has no on-screen
   keyboard, so 390x420 is a 420 px tall viewport, not a real keyboard. The
   layout is proven against `visualViewport` maths and events; the iOS/Android
   keyboard animation and the real inset remain **unverified until the owner
   opens the preview on a phone**.
3. V2 storage, the send route, Discord acceptance of the V2 payload, the custom
   id rewrite: unchanged from round 2 (`02-round2-parity.md` §7).

## 8. Tests

```bash
LD_LIBRARY_PATH=/tmp/nssstub .venv/bin/python prototype/nero-editor/tests/test_preview.py
# 244 passed, 0 failed   — exit 0, ~3 min
node scripts/test_nero_legacy.js
# 68 passed, 0 failed
PATH="$PWD/.venv/bin:$PATH" npm test
# 41 harnesses, 1 failure: scripts/test_dashboard_streak_prestige_mvp.js (known on main)
.venv/bin/python scripts/run_python_tests.py dashboard -j 4
# 13 files | skipped 1 | passed 11 | known failing 1 | NEW failing 0
```

Round 3 adds 119 checks. For each of 1440x800, 390x740, 390x420 and 320x640, for
each of the four pickers and each text field type found on the page (text body,
embed title, embed description, button label, select option, footer):

* the focused field's rectangle intersects neither the panel nor
  `.app-header`, `.mobile-tabs`, `.format-bar` or `.statusbar`;
* the caret line (measured with an invisible mirror, so wrapped Arabic is
  handled) is inside the viewport and over no panel;
* no `dialog[open]` exists while a picker is open — there is no backdrop;
* on a phone the sheet height is at most half the screen;
* a screenshot with the picker closed and one with it open, per viewport
  (`26-r3-…-field-focused.png`, `27-r3-…-emoji-open.png`).

Plus: the emoji panel takes several picks and stays open; Back closes it; a
phone does not focus the search box (a desktop does); writing mode hides the
chrome, keeps the format bar at the keyboard edge, shows the count and restores
in place; six lines autosize; the summary is the first line with `dir="auto"`;
long Arabic labels stay reachable with no horizontal scroll; the Action Sets
manager creates, edits and deletes.

One test-harness fix was needed and is not cosmetic: the suite started the
preview server with `stderr=subprocess.PIPE` and never read it. The dev server
logs every request, so with round 3's extra traffic the pipe filled, the server
blocked on write, and the suite failed with "the page will not load" halfway
through. It now logs to a file and prints the tail if a 500 or a traceback
appears.

## 9. Scaffolding (unchanged, still to remove before merge)

The preview-build removals in `README.md` are unchanged and complete:
`base.html` sidebar entry, the `NERO_PREVIEW_BUILD` route and
`inject_preview_build()` in `dashboard/app.py`, `scripts/run_preview_server.py`
with `install_preview_session`, and the preview-only checks in the acceptance
suite. `editor-panel.js` is **not** scaffolding: it is part of the editor.
