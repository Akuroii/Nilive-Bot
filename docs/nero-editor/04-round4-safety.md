# Round 4 — fewer things, honest saving, and a preview that answers

> **Note on this branch.** The round notes below were written on
> `arena/c13682d3-nilive-bot`, which shipped a preview launcher (a throw-away
> database and an automatic reviewer session) so the editor could be reviewed
> without Discord OAuth. This branch removes that launcher; its mentions below
> are history, not what runs here. See `README.md` at the top of this folder.

> Rule for this round: **the page must tell the truth about what it saved, and
> nothing in it may send or reload.**
> Branch `arena/c13682d3-nilive-bot`. No merge, no pull request, no deploy, no
> schema change, no send. The old `/embed-builder` template, its scripts and
> every backend route are untouched: `git status` lists no change under
> `dashboard/templates/manage/embedbuilder.html` or `embed-composer.js`, and
> `node scripts/test_nero_legacy.js` still reports 68 passed.

## 1. What was reported, and what it was

| Reported | Measured at HEAD before this round |
| --- | --- |
| The `⋯` menu is a junk drawer | 11 entries in one column, including a nested `Developer` submenu; the fixtures, payload, copy-payload, Reset, the guild picker and the target picker all lived in it. At 320 the column ran past the bottom of the screen and the target picker was two taps deep |
| "Nero saved this draft" implies a server has it | the footer said `Saved` with a green dot; the truth is IndexedDB on this device (`editor-draft.js`) |
| Offline / failed / expired save is a dead end | the offline case had no wording at all; the templates dialog replaced its list with "No saved templates" on any failure, which reads as *the server has none* |
| Two tabs overwrite each other | two tabs on the same draft both wrote to the same IndexedDB key with no detection |
| Preview buttons do nothing | `renderButton`/`renderSelect` set `disabled = true`: the preview was a picture of a message |

## 2. One menu, and the things that left it

The `⋯` menu is now five fixed entries in three groups:

```
Templates…            manage this draft
Import / Export…
Action Sets…  server-wide
Copy Classic to V2    (hidden in V2 — there is nothing to copy from)
──────────────────
Reset this draft      (danger, last, still two-tap)
```

Everything else moved to where it belongs:

* **Server and channel are visible.** A `.workspace-bar` line sits above the
  blocks: `Server` (the draft's guild), `Send to` (channel/thread), and
  `Undo` / `Redo` / `Send` on the right. `Send` exists, is `disabled`, and says
  "Sending arrives in the next stage" in its `title` — the button the channel
  picker is being put next to, without pretending the stage is done.
  On a locked guild the server select shows the one real server and is
  disabled; on the preview build the mock list is offered, as before.
* **The developer tools have their own panel.** `Fixtures…`,
  `Serialized payload…` and `Copy payload JSON` live behind a `Dev` button that
  only this preview template renders. The panel is the same `NeroPanel`
  popover as `+ Add` and `⋯` — one panel system, no new geometry.
* **No item is cut off at 320.** The menu is measured in the suite: every
  `.menu-item` rectangle is inside the menu rectangle, the menu is shorter
  than the screen, and the document still does not scroll sideways.

`HISTORY` is spent carefully: `+ Add`, `⋯` and `Dev` are three triggers for one
panel slot. Switching from one to another keeps the single history entry
instead of pushing or popping a second one (see §5, bug 2).

## 3. Saving that says where the draft is

| State | Footer text |
| --- | --- |
| new | `New draft · nothing saved yet` |
| saving | `Saving…` |
| saved | `Saved on this device · 14:07` |
| unsaved | `Unsaved changes…` |
| failed | `Save failed: <reason> (your edits are still here)` + **Retry save** |
| offline | `Offline · saved on this device · 14:07` (the dot turns grey) |
| two tabs | `Another tab saved this draft · nothing was overwritten` + **Review** |

* `renderSave()` is the only place that writes the footer; it reads
  `state.save`, `state.net.online` and `state.conflict`. The green dot means
  "stored on this device", never "the server has it".
* `online`/`offline` events flip the wording live; autosave keeps running while
  offline (IndexedDB is local), so editing continues and the text says so.
* `apiJson()` refuses to fire while `navigator.onLine === false` and throws an
  error marked `offline`; a 401/403 is marked `auth`. `apiErrorText()` turns
  both into sentences: *Unavailable offline — your text is still here.* and
  *Session expired — sign in again, then retry. Nothing was lost.*
* Failed reads no longer lie: `refreshTemplates()` keeps the list the dialog
  already had and says why it is stale; `loadActionSets()` keeps its rows and
  shows `List not refreshed: …` above them. Nothing typed into either dialog is
  cleared on failure — the suite types a name, cuts the network, and checks the
  box still holds it.

## 4. Two tabs, one draft — detect and ask

Each tab has an id and one `BroadcastChannel('nero-draft')`. After a successful
save the tab posts `{tabId, key, hash, at}`. A tab that hears a save it did not
make compares the hash with its own document:

* identical → nothing happens (the common case: one tab, one save);
* different → `state.conflict` is set, the footer says *nothing was
  overwritten*, and `#conflict-dialog` asks which copy to keep.

While a conflict is pending, `saveNow()` returns early — the other tab's write
is never silently overwritten. `Keep mine` clears the flag and saves;
`Load the other tab` stores the local copy as the **restorable** copy first,
then adopts the stored one. `Decide later` closes the dialog and leaves the
`Review` button in the footer.

## 5. One restorable copy before anything destructive

`keepRestorable(label)` writes the current document to `drafts:<key>:restore`
(same store, separate key, overwritten by the next destructive step) and shows
**Restore previous draft** in the footer. It is called before:

* import / template load (`adoptDocument`),
* a fixture replacing the draft (`loadFixture`),
* `Reset this draft`,
* `Load the other tab` in the conflict dialog.

`restorePrevious()` swaps the two: the document on screen becomes the copy and
the copy becomes the document, so restoring is itself reversible.

## 6. The preview answers a click

`renderButton`/`renderSelect` no longer disable themselves. They annotate
themselves (`data-ne-item`, `data-custom-id`, `data-ne-url`) and a delegated
click handler in the editor explains what the real bot would do in a
`#preview-sim` card under the message:

| Click | What the card says |
| --- | --- |
| role button | *The bot would add or remove the role “Gamer”…* + this draft's panel rule (`one role at a time`, `up to N`, `asks for confirmation`), and that server-side hierarchy checks are not simulated |
| role select | the range (`1–1 choice(s)`) and every option as a chip; picking one names the role it would give or take |
| action menu | every option as a chip; picking one shows the Action Set's message, publicly or privately, and that it is simulated |
| link button | the URL as text and an **Open in a new tab** confirm — nothing opens until it is pressed |
| collapsible | the native `<details>` opens and closes in place |
| `||spoiler||` | a hidden span; a click reveals it, and it stays revealed through the autosave re-render (`state.revealed` survives `render()`) |

Every card carries a **Preview** badge and an **Edit this** button that opens
the block that produced it (`Edit this` → open the block, switch to Edit on a
phone, scroll it into view, focus its first field, flash it for 1.4 s).

Binding a click to a block is done without changing the payload: buttons are
matched by the role id inside their `custom_id` (`rr_<roleId>_draft`), selects
by prefix plus order (`rr_sel_*` ↔ role-select blocks, `act_sel_*` ↔ action
menus), link buttons by URL. Unmatched controls still get an explanation, just
no *Edit this*.

**Nothing in the preview sends, navigates or reloads.** The suite counts
document loads and compares `page.url` around every preview interaction, and
asserts that no dialog and no panel opened.

## 7. Bugs found while doing it (and fixed here)

1. **A tap in the preview was swallowed after editing a field.**
   `#blocks` listened to both `input` and `change`; leaving a textarea fires
   `change`, which re-rendered the preview *during* the pointer press, so the
   element under the finger was gone before mouseup and no `click` was ever
   dispatched (Chromium only emits `click` when press and release share a
   target). Proof: a capture listener saw `pointerdown` on the spoiler and a
   `MutationObserver` recorded the re-render at that instant; `element.click()`
   worked, a real mouse press did not. Fixed by ignoring `change` for
   `TEXTAREA`/`INPUT` (they already commit on `input`), so the first tap always
   lands.
2. **Switching panels could leave the page.** `close()` popped its history
   entry with `history.back()`; opening a second panel in the same gesture
   pushed a fresh one, the queued popstate then closed it (or, one press later,
   `back()` walked off the document to `about:blank` — reproduced in the
   suite). Fixed in `editor-panel.js`: the popstate caused by `close()` is
   flagged and ignored, a trigger press is not treated as an outside click, and
   a panel switch **reuses** the existing entry instead of pushing another.
3. **`Edit this` used the wrong selector** (`.block[data-id]`; blocks carry
   `data-block-id`), so it highlighted nothing. Found by the round-4 check that
   asserts the target block ends up open.
4. **`Dev` pushed the header past 320 px** (`scrollWidth` 347): the 320 header
   is now compact (brand mark hidden, tighter buttons, 10 px `Dev`).

## 8. Acceptance run

```
LD_LIBRARY_PATH=/tmp/nssstub .venv/bin/python prototype/nero-editor/tests/test_preview.py
# 311 passed, 0 failed   — exit 0, ~3.5 min
```

Round 4 adds 67 checks: menu contents and clipping at 320, panel switching with
no reload, the workspace bar (server visible, channel beside a disabled Send,
undo/redo reachable), the footer's words in five states, a real network cut
(`context.set_offline`) and a 401 (route fulfil), the restorable copy before a
fixture swap, two tabs in one context (conflict raised, nothing overwritten,
`Load the other tab` adopts, the replaced copy is restorable), and the preview
interactions (role button, select, action menu, link, spoiler, collapsible,
`Edit this`), each with a navigation/`load` guard.

The repository suites are unchanged by this round:

```
node scripts/test_nero_legacy.js                              # 68 passed
scripts/run_python_tests.py dashboard -j 4                    # 11 passed, 1 known failing, 0 new
npm test                                                      # 41 harnesses, 1 known failure
```

`tests/test_command_groups.py::test_rendered_dom_editor_reduction` fails on this
sandbox **with and without** this branch's changes (checked by stashing): it is
a pre-existing environment failure, not a round-4 regression.

Screenshots (regenerated by the run): `01..27` as before, plus
`30-r4-320-more-menu.png` (the five-entry menu at 320, danger entry last),
`31-r4-desktop-restore.png` (Restore previous draft after a fixture swap),
`32-r4-two-tabs.png` (the conflict dialog, both copies still on disk),
`33-r4-preview-role-button.png` (the simulated role answer + Edit this),
`34-r4-preview-link.png` (a link button showing its URL, not opening it).

## 9. Not verified

1. **The phone keyboard.** Still simulated (`390x420` is a 420 px-tall
   viewport, not a keyboard). Round 4 does not change this; a real device is
   still the gate.
2. **Sending.** There is no send path and the `Send` button is disabled. The
   preview says what the bot *would* do; it never does it.
3. **Real Discord interaction.** No component interaction, no role grant, no
   permission check was exercised — the simulation is explicit about that
   ("Server-side hierarchy checks are not simulated").
4. **BroadcastChannel across real devices/browsers.** Two tabs in one browser
   context are proven; Safari/iOS behaviour and cross-device tabs are not.
5. **IndexedDB eviction.** "Saved on this device" is true, but a browser may
   evict storage under pressure; nothing here asks for persistent storage yet.

## 10. Next

The owner's real-phone test remains the gate. After it: the send stage (raw
REST JSON for V2, per-message error handling, `allowed_mentions`, custom-id
rewrite), at which point `Send` stops being disabled and this round's "nothing
sends" guarantee becomes a test-only mode.
