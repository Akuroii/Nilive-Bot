# Round 5 — a Save button, several named drafts, one choice per button

> **Note on this branch.** The round notes below were written on
> `arena/c13682d3-nilive-bot`, which shipped a preview launcher (a throw-away
> database and an automatic reviewer session) so the editor could be reviewed
> without Discord OAuth. This branch removes that launcher; its mentions below
> are history, not what runs here. See `README.md` at the top of this folder.

> Rule for this round: **the message is still the only thing on screen, and
> every new control must be able to say what it did.**
> Branch `arena/c13682d3-nilive-bot`, on top of `9352912`. No merge, no pull
> request, no deploy, no schema change, no send. The old `/embed-builder`
> template and its scripts are untouched; `npm test` / `node
> scripts/test_nero_legacy.js` are unchanged (68 passed).

## 0. What was taken from the second prototype, and what was not

The prototype zip the owner attached was **not present in this sandbox**
(`prototypes/message-editor/` does not exist here; only empty process markers
were left behind). The six written requirements were used as the spec, and the
prototype's ideas were rewritten inside our own modules — nothing was pasted,
and none of its three rejected patterns came along:

| Prototype idea | Here |
| --- | --- |
| Save button + dirty badge | `#save-btn` in the workspace bar, the state lives in the footer |
| Several named drafts | `⋯ → Drafts…`, on this device, per server and format |
| Operation-choice button with typed fields | one `Button does` select, only that choice's fields |
| Tappable problem count | one compact line above both panes, list in a popover |
| Sticky nested parent header | `.block.has-children > .block-head` |
| Stacked phone bar | full-width `Server` and `Send to`, labels kept |

**Not copied:** the tall header, the always-visible draft-name field, the
toolbar of selects.

## 1. Save, as a named template

A draft has always autosaved to this device (`editor-draft.js`, its own line in
the status bar). Save is the *other* thing: a named template on the server that
survives a cleared browser.

| Step | What happens |
| --- | --- |
| Nothing saved yet | button reads `Save`, `data-state="new"`, footer says nothing (no dead line) |
| First Save | `#save-name-dialog` asks for a name — one dialog, no standing name field. Empty name is refused with a reason |
| Saved | footer: `Template “roles-panel” · saved`, button tinted by `data-state="saved"` |
| An edit after that | footer: `Template “roles-panel” · unsaved`, `data-state="dirty"` (amber) |
| Save again | updates **that** template, no question, no dialog |
| `Ctrl S` / `Ctrl+S` | the same path, and it works while the cursor is in a text field |
| V2 | button `disabled`, `data-state="blocked"`, `title` and footer both name the missing V2 storage; the local draft keeps saving |
| Another template's name typed in | `#save-name-dialog` switches to *Overwrite this template?* — nothing is written until that button is pressed. The Templates dialog refuses one click too (`template-save` needs a second click for a name that already exists) |

The dirty test is a comparison, not a guess: the serialized document at the
moment of the last successful save (`state.template.snapshot`, `L.toLegacy`)
against the current one.

The binding belongs to the document that is open. Switching server, format or
draft, restoring the previous copy, or reloading the page clears it, so a
reload never claims a template it has not read — and the next Save asks for a
name (or asks before replacing one). That is deliberate; see §7.

## 2. Several named drafts per server

IndexedDB now holds `guild:format:<draftId>` records instead of one
`guild:format` record; the id the page is looking at lives in
`localStorage` (`nero-proto-draft-<guild>:<format>`), so every call site of
`loadDraft` / `saveDraft` kept working unchanged.

* The round 1–4 single record is **migrated** on first read into the `default`
  draft (`Draft 1`), name included. Nothing is deleted; the legacy key is left
  alone.
* `⋯ → Drafts…` lists every draft for the current server **and format** with
  its name and when it was last written; the open one says `Open now`.
* `New draft` takes a name, opens empty, and becomes the open draft. Twelve is
  the cap, said out loud when it is reached.
* `Open` flushes the pending autosave first, then swaps documents.
* `Delete` is two-step: the first click turns the row's button into `Delete?`
  and the status line says "Tap Delete again". Deleting the open draft moves
  to the next one; the deleted draft's attachment bytes and its restorable
  copy go with it.
* The footer names the draft (`Server · draft “Members panel” · Classic`).

## 3. One button, one choice: "Button does"

`button.does` is `role` | `link` | `action` (documents from earlier rounds
derive it from `style === 'link' && url`).

| Choice | Fields shown |
| --- | --- |
| Gives a role | Role, Style, Restrictions (required role, expiry, boosters) |
| Opens a link | Link URL only (link buttons are grey in Discord) |
| Runs an Action Set | Action Set picker, Style, and a line that says Action buttons are saved here but sending arrives with the send stage |

Switching never clears anything: the role id, the URL and the Action Set stay
on the button, and a line under the fields says what is being kept
(`Kept for switching back: role Gamer · the link URL`). The suite switches
role → link → action → role and proves the role and the URL are still there.

Serialization follows the choice: a link is `style 5 + url`, an action button
is `custom_id: act_btn_draft_<setId>`, a role button is the existing
`rr_<roleId>_draft`. Template JSON carries `does`, `action_set_id` and
`action_set_name`, so a round trip through Classic or through the old
`embed_templates` shape does not forget the choice. Validation warns (not
errors) that an Action button cannot be sent yet, and a preview click on one
answers with that Action Set's reply text.

## 4. One compact problems line

The permanent box in the preview head is gone. In its place, one pill above
both panes: `No problems` (green), `1 problem`, `2 problems` (amber for
warnings, red for errors). Tapping it opens the list in the same
`NeroPanel` popover every other panel uses; tapping an entry closes the panel,
opens the block and scrolls it into view. When the last problem is fixed the
panel closes itself and the pill goes back to `No problems`.

`window.NeroProto.issues()` keeps its exact shape — the round 1–4 assertions
still pass unchanged.

## 5. A parent that stays in sight

* A block with children gets `.has-children`; only those headers pin, and a
  nested parent pins one step lower than its own parent (`--depth`).
* The offset is **measured**, not summed: `--ne-sticky-top` = the shell topbar
  plus the tallest thing sticky at that line (the editor header and the
  workspace bar share one line on a wide screen; on a phone the tabs are the
  line). The first attempt added the two heights and left a ~70 px dead band
  of scrolling content above the pinned header — the screenshot in §8 shows
  the fixed version.
* Nesting now reads as a **guide line** (`2px` left border on `.nested-blocks`)
  with a small indent: 8 px per level capped at 24 px on a desktop, 6 px capped
  at 12 px on a phone (it was 14/44 and 10/20). At 320 the narrowest block is
  still 260 px wide.

## 6. A phone bar that does not clip

At ≤560 px `Server` and `Send to` each take a full line, labels included; the
actions row (`Undo` `Redo` `Save` `Send`) follows. The suite measures the
selected option's text against the select's inner width at 390 and at 320 and
requires it to fit — the old 130 px half-width selects could not.

Two related phone fixes found while measuring:

* the workspace bar is `position: static` below 980 px (round 4), so it
  scrolls away instead of hiding under the header — the block headers that pin
  now clear the tabs, not the bar;
* the footer keeps one line: `#save-status` ellipsises instead of wrapping, and
  when `Restore previous draft` is on screen the template state gives up its
  room (the Save button's colour still says saved vs unsaved).

## 7. Evidence

```
354 passed, 0 failed        prototype/nero-editor/tests/test_preview.py
 43 of those are new, one per behaviour above
311 passed, 0 failed        the same suite before this round
```

Per-item screenshots (1440 and the phone widths), all inside the dashboard
shell:

| File | Shows |
| --- | --- |
| `40-r5-save-1440.png` | Save in the bar, footer naming the saved template |
| `41-r5-save-v2-1440.png` | V2: Save disabled, the reason on the button and in the footer |
| `42-r5-drafts-1440.png` | the Drafts dialog: two drafts, one open |
| `43-r5-button-does-1440.png` | `Button does`, only that choice's fields, "kept" line |
| `44-r5-problems-1440.png` | the one-line problems pill after the text was fixed |
| `45-r5-nesting-1440.png` | a pinned parent header over its children, guide line |
| `46-r5-phone-390.png`, `46-r5-phone-320.png` | full-width Server / Send to, actions, problems pill |

The headless container has no emoji font (boxes in screenshots); payload and
layout are unaffected.

## 8. What is not verified (honest list)

1. **The template binding is not persisted.** A reload forgets which template
   the message came from; the next Save asks for a name again, and refuses to
   replace an existing one on one click. Persisting it means a field in the
   draft record — worth doing when the send stage lands.
2. **Action buttons are still not sendable.** The draft and the template keep
   them; the send route would reject a button with no `role_id`. The problems
   line says so on every document that has one.
3. **V2 templates** are still refused (no V2 storage): the button is disabled
   with the reason, and the local draft + JSON export stay available.
4. **The phone bar is now two rows of selects plus an actions row.** It fits
   and nothing is clipped at 320, but whether that is too much chrome on a real
   phone is exactly what the owner's phone test has to answer — the alternative
   (half-width selects) clips `Nero Preview Server` and `Pick a channel or
   thread (mock)`.
5. **Draft count cap (12)** and **12 drafts' worth of IndexedDB** are not load
   tested; the failure path is the existing save-error banner.
6. **The second prototype** could not be read (missing from the workspace), so
   "take the best ideas from it" was done from the owner's six-point list.

## 9. Next step

Owner's phone test of this build. After it: the send stage (raw REST JSON for
V2, `allowed_mentions`, per-message error handling in `restore_views`,
`normalize_template_doc` with a format discriminator, the Action button's real
`custom_id`), and the template binding written into the draft record.
