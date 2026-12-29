# Round 7 — the owner's notes, then a Draft PR

> Rule for this round: **every claim on this page has a check behind it, and
> the branch that goes to review contains the product, not the preview.**
> Branch `arena/c13682d3-nilive-bot`, on top of `ad03a32` (round 6). No merge,
> no deploy, no schema change, no send. The old editor
> (`dashboard/templates/manage/embedbuilder.html` and its scripts) is untouched.
>
> Read this next to `06-round6-templates.md`: round 6 made a template survive
> a save, round 7 is about the things the owner found by using it.

## 1. New from starter

`⋯ → New from starter…`, directly under `Drafts…`. Three examples, each one
line of what it makes:

| Starter | What it is | Formats |
| --- | --- | --- |
| **Role panel** | An intro line and buttons that hand out roles, with the panel set to ask before granting, max 2 roles | Classic, V2 |
| **Actions menu** | A select menu whose two options run two Action Sets that travel inside the document | Classic, V2 |
| **Announcement with files** | An embed announcement plus an empty files block, so "add your banner" is one tap away | Classic |

*Loading one creates a new draft and overwrites nothing.* The six things that
have to be true, and the check that says so (`round7_suite`):

| Promise | Check |
| --- | --- |
| A starter is a draft of its own | `starting one opens a draft of its own` — the draft list grows, the new draft is named after the starter and holds the document |
| The work that was open is saved first | `the draft that was open is still there, word for word` — the text typed before starting a starter comes back after switching to it |
| No server row is touched | `no server template was written` |
| It says what it did | `it tells you nothing was replaced` (toast) |
| The roles are this server's | `the panels' roles come from this server's list` — every seeded button points at a role the role picker also offers |
| V2 is not offered what V2 cannot carry | `V2 offers the two it can carry, not the embed one` |

**The 40-component tree stays developer data.** It is in
`NeroStarters.developerList()`, is never rendered in the dialog, and is checked
twice: in the browser (`the 40-component tree is not offered`) and in
`scripts/test_nero_starters.js` (`it is exactly 40 components`, `the
40-component tree is never offered to a user`).

`scripts/test_nero_starters.js` (48 checks) is the other half: every starter is
built, written out as a template row, read back, and diffed field by field —
a starter that would load as `blocked`, or lose a key on its first save, is a
starter that should not exist.

## 2. "Add → Embed does not work"

The owner was right, and it was not one bug but two, both in the same three
lines of code:

1. **The scroll targeted a sticky element.** `scrollIntoView` was called on the
   block, and the block's head is `position: sticky` — the browser counted the
   head as already visible and scrolled nothing. On a 1440×900 screen the new
   embed started at y=358 and ran to y=1063: its head and title were on screen,
   everything that makes it an embed was below the fold, and the only thing
   that visibly moved was the Add menu closing. Measured before the fix:
   `window.scrollY` stayed **0** after Add → Embed.
2. **Smooth scrolling is optional.** `behavior: 'smooth'` is an animation the
   engine may skip (headless, reduced motion, a busy tab). Even with the
   target fixed, the page did not move in the acceptance browser.

Now `revealBlock()` computes the offset itself (head just under the sticky
chrome, or centred when the whole block fits), scrolls whatever element
actually scrolls, and checks after 340 ms whether the animation happened — if
it did not, it jumps. The block is also ringed for 1.6 s (`just-added`) and the
toast says *"Embed added — its fields are open"*, so "nothing happened" cannot
be the reading.

Checks: `Add → Embed adds an embed block`, `the new block is open, not just
added`, `its fields are on screen, not below the fold`, `it says what happened`
at 1440, and the same first-field-in-viewport check at **390 and 320** with the
page not scrolling sideways.

**V2 now shows what it does not have.** The Add menu used to hide `Embed` in
V2, which is indistinguishable from a broken button. It is now a disabled
entry — `Embed · V2 uses Container instead` — with `aria-disabled`, a title,
and no effect on tap:

```
round 7 add: V2 shows Embed, disabled, instead of hiding it
round 7 add: V2 says what to use instead
round 7 add: tapping the disabled Embed adds nothing
```

`addBlock()` also refuses a type the current format cannot carry and says so,
rather than adding something invisible.

## 3. The owner's two features

### 3a. The confirmation setting

It reads, word for word, **"Require confirmation before giving or removing
roles"** — on its own full-width row under Panel mode and Max roles, with a
hint that says what it does ("The member taps again to confirm, and the bot
changes nothing until they do"). It was `Confirmation: Ask before granting`,
squeezed into the third column of a three-column grid, which is exactly the
"hard to find" the note describes. Two more things make it findable:

* the collapsed row now summarises the panel: `3 buttons · … · max 2 roles ·
  asks for confirmation first` (`editor-doc.js`, `describe`);
* the preview's panel simulation still says it when the panel asks first.

Checks: `the setting reads the owner's sentence, word for word`, `it is on
screen when the block opens, not buried`, `it is off on a fresh panel`,
`turning it on is saved in the row the old editor reads`
(`panel_config.require_confirmation === true`), `the collapsed row says the
panel asks first`.

The old page keeps its own label ("…giving/removing roles" with a slash); the
old editor is frozen, both pages write the same `panel_config.require_confirmation`
column, and the new wording is the owner's.

### 3b. Attachments: 10 files, 100 MiB, the server's per-file cap

The limits were already right — the editor reads `file_bytes_max` and
`total_bytes_max` from `GET /api/embedbuilder/upload-limit` (the same route the
old page uses) and the ten-file cap from Discord's own number. What was
missing was proof, with **real bytes**:

| Check | How |
| --- | --- |
| The cap is the server's, not a copy | `the per-file cap is the server's number, not a copy` — compares `NeroProto.limits()` with the endpoint's JSON |
| One byte over the cap is refused | `a real file over the per-file cap is refused, with the cap named` — a real 20 MiB + 1 byte file, message names the cap, nothing attached |
| Exactly at the cap is accepted | `a file exactly at the cap is accepted` — a real 20 MiB file, its bytes are stored |
| Ten files fit, the eleventh does not | `ten files fit`, `the eleventh is refused by the ten-file limit` — nine real 1 MiB files |
| The usage line states all three | `the usage line states all three limits` — `10 / 10 files · … / 100.0 MB total · 20.0 MB per file` |
| The 100 MiB ceiling itself | `the file that would pass 100 MiB is refused at the total` |

One honest note about the last row: the five files that fit under the ceiling
declare their size (`Object.defineProperty(file, 'size', …)` on a real `File`
in a real `DataTransfer`, through the real `change` handler) instead of
carrying 95 MiB of zeroes. The rule is a size comparison — no byte of a file is
read to apply it — and pushing 100 MiB through the browser every run would only
measure the disk. Every other attachment check uses real bytes.

## 4. The second prototype

**The branch `proto/nero-message-editor-audit` does not exist.** Checked
directly rather than assumed:

```
$ git ls-remote --heads origin | wc -l
199
$ git ls-remote --heads origin | grep -i "proto\|nero\|message\|editor\|audit"
(no output)
$ git fetch origin proto/nero-message-editor-audit
fatal: couldn't find remote ref proto/nero-message-editor-audit
```

So this section is empty on purpose: **no "it does better" list, no adopt, no
reject.** Writing either from the owner's one-line description would be
invention, and a round that invents its comparison is worse than a round that
says it could not read the file. When the branch (or the zip) arrives, the
comparison is a separate, small round — the starter catalogue in §1 came from
the same description and is already in place.

## 5. The phone walk at 390 and 320

Method: a scripted walk (`walk.py`, kept out of the repo) that opens the editor
at 390×740 and 320×640 and visits every feature the parity audit lists —
content, every embed field, attachments, role buttons and all seven per-button
settings, the three panel modes, role select, action menu and Action Sets, the
send-to picker, templates, drafts, starters, JSON import/export, undo/redo, the
payload dialog, problems, the emoji picker, the mention panel, writing mode and
the preview tab — and measures each one: horizontal page overflow, elements
outside the viewport, text clipped without an ellipsis, hit targets under 28px,
and every open dialog (does the card fit, does the close button stay reachable,
does the body scroll).

Result: **no horizontal overflow anywhere, no clipped text, no unreachable
control** at either width. What it did find:

| Finding | Where | What was done |
| --- | --- | --- |
| **The save dialog's Cancel did not cancel** — `submit` was caught and `preventDefault()`ed for every submitter, so Cancel ran "save with an empty name" and the dialog stayed; Escape was the only way out | every screen, worse on a phone | **Fixed**: the submit handler lets a `value="cancel"` submitter close the dialog. Check: `the save dialog's Cancel actually cancels` |
| **The starter dialog was taller than a 320px screen** (631px card, no scroll) | 320 | **Fixed**: `dialog { max-height: calc(100vh - 20px); overflow: auto }` for every dialog, and the starter list scrolls inside the card (`min(52vh, 420px)`), so Close never moves. Checks: `the starter dialog fits the screen`, `its Close button is reachable`, `the starter list scrolls inside the card` |
| **V2's Add menu is eleven entries tall at 320** and ended mid-list, looking complete | 320 | **Fixed**: the menu scrolls with a fade at its bottom edge (`#add-menu::after`), so "there is more" is visible |
| **Header buttons were 27px tall** (Classic / V2 / Add / Dev / ⋯, and Undo / Redo / Save / Send) | both | **Fixed**: 32px minimum below 980px; the bar still fits on one line, no page overflow, and the measured bar/status heights are unchanged (167 / 37px) |
| The emoji grid shows empty boxes for some emoji | both | **Not a product defect here**: this container has no full emoji font. On a phone the system font draws them. It is listed as *cannot be judged in this sandbox*, not as fixed |
| The Add menu, the mention panel and the emoji picker are bottom sheets that cover the block being edited | both | **Left alone**: that is the phone writing model from round 3, and the sheet has to cover something. The text field stays visible above it |
| Role buttons' seven per-button settings are long enough to scroll a whole screen | both | **Left alone**: they are the same seven fields the old page has; collapsing each button (already the default) keeps the block short |

The walk is not a substitute for the owner's phone: it can measure geometry,
not feel. It is also how the Cancel bug was found — the suite had only ever
closed that dialog with Escape or by saving.

## 6. The Draft PR

**<https://github.com/Akuroii/Nilive-Bot/pull/200>** — branch
**`nero-editor-draft-pr`**, built as a copy of this branch's tip `5a17b0f` with
the preview scaffolding removed (commit `059bc55`). It is a Draft: no review
requested, nothing merged, nothing deployed, `/embed-builder` stays the default,
and the new editor cannot send. The branch was pushed without force; `main` was
not touched.

**Removed from the copy** (and proved absent by `grep -r` over the whole tree,
see the PR text): `scripts/run_preview_server.py` (the launcher),
`install_preview_session` (the automatic owner session), every
`NERO_PREVIEW_BUILD` reference, the `MESSAGE EDITOR` sidebar entry in
`base.html`, the `prototype/` acceptance harness, `editor-fixtures.js` and the
mock guild/roles/channels data.

**Put in its place**, so the copy is a working page and not a dead one:

* `/embed-builder/preview` is a normal page behind `@require_page("embedbuilder")`
  — the same permission as `/embed-builder` — instead of a route that only
  exists under an environment flag and opens without a session;
* roles and channels come from `GET /api/guild/roles` and
  `GET /api/guild/channels`, the two endpoints the old page already calls,
  loaded at boot; when they fail the pickers say so instead of showing fake
  servers;
* the starters build from those real roles.

**The guard still holds**: a request without a session to
`/embed-builder/preview` is redirected to `/login`. The PR branch's
`tests/test_editor_route_guard.py` (5 checks) pins that, the `require_page`
wrapper on the view, the owner's 200 with their own `data-guild-id`, and that
`/embed-builder` still answers 200 without redirecting.

**Tests were run on the PR branch itself**, not on this one: the three node
harnesses (`test_nero_roundtrip.js` 80, `test_nero_legacy.js` 71,
`test_nero_starters.js` 43 — the developer stress tree went with the fixtures),
the pytest files that cover the row contract, and the new route-guard test —
36 passed. The 435-check browser suite is **not** in the PR and
could not run there — it drives the preview launcher, which is exactly what the
PR must not contain. The PR description says so in the "what is unverified"
section.

## 7. Honest gaps

1. **The second prototype was not read.** Its branch is not on the remote (§4).
2. **The browser suite does not run on the PR branch.** It needs the launcher.
   Everything the suite proves is proved on this branch; the PR carries the
   node and pytest proof only.
3. **The new editor cannot send**, in either branch. `Send` is disabled and
   says why; the draft stays local. Sending is the next round's job, after the
   owner's phone test.
4. **Roles and channels on the PR branch are loaded but not cached**: a reload
   with no network leaves the pickers empty and says so. The old page behaves
   the same way.
5. **The 100 MiB ceiling is checked with declared sizes** (§3b) — real bytes
   for every other attachment case.
6. **The starter roles are the first three of the server**, not a curated set.
   A server whose top roles are staff-only will seed a staff-looking panel;
   the owner swaps them in the editor, which is the point of a starter.
7. **The phone walk cannot judge emoji glyphs or feel**, and it ran in a
   headless Chromium, not on iOS Safari.

## 8. Files

| File | What changed |
| --- | --- |
| `dashboard/static/js/embed/nero/editor-starters.js` | **new**: the starter catalogue, built from blocks the editor can fully edit |
| `dashboard/static/js/embed/nero/editor-app.js` | `revealBlock()` (the Add → Embed fix), disabled `Embed` in V2 with its reason, the starters dialog and `startFromStarter()`, the owner's confirmation row, `blockType` hook, toast on add, the Cancel fix |
| `dashboard/static/js/embed/nero/editor-doc.js` | the role-panel summary now states the panel's mode, max and confirmation |
| `dashboard/static/js/embed/nero/editor-draft.js` | `createDraft(…, doc)` — a starter draft is written with its document in one transaction |
| `dashboard/templates/manage/embed_builder_preview.html` | the `New from starter…` entry, `#starters-dialog`, the starters script |
| `dashboard/static/css/nero-editor.css` | starter cards, unavailable menu entries, the just-added ring, the confirmation row, dialog max-height/scroll, phone menu fade, 32px touch targets |
| `scripts/test_nero_starters.js` | **new**: 48 checks over the catalogue and every starter's round trip |
| `prototype/nero-editor/tests/test_preview.py` | `round7_suite` — 45 checks |
| `docs/nero-editor/07-round7-owner-notes.md` | this file |
| `docs/nero-editor/screenshots/50…55-r7-*.png` | the starters dialog (1440, 390, 320), Add → Embed, the disabled Embed in V2, attachments, the confirmation row |
