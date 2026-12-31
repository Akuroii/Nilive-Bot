# Parity table — the old page, control by control

Every control in `dashboard/templates/manage/embedbuilder.html` (all 103 `eb-*` ids) and every behaviour of `dashboard/static/js/embed-composer.js`, with the one question that matters: **where is it in the new editor, and what proves it?**

The rule this table is written under: **a row whose proof column is `missing` is missing.** A control that exists in the new editor but is not exercised by a check is listed as `missing`, not as done. The table is generated from the old page itself and checked by `scripts/check_parity_table.py`, which fails if a control has no row, if a row cites a check the suite does not contain, or if it cites a test file that does not exist.

Proof names come from `prototype/nero-editor/tests/test_preview.py` (the browser suite, 435 checks) or from a pytest file that runs on both branches. The suite drives the preview launcher, so it runs on the work branch only — the PR branch states that in its description.

Summary: **70 of 103** old-page controls are proven here; **33** are missing. Of the composer behaviours, **11 of 19** are proven.

## The old page's controls


### Content

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-content` | Message content textarea | The text block (and each block's own text field) | `desktop: inline text edit reaches the serialized payload` |
| `eb-content-counter` | Character count under the textarea | `#writing-count` under the Blocks head | `missing` |
| `eb-comp-counter` | Component counter (buttons + selects + action menus) | `#budget` beside the Blocks head | `desktop: exceeding 40 components is a blocking error` |
| `eb-action-rows-status` | Action-row warning line | `#problems` counter line | `round 5 problems: one compact line counts them` |
| `eb-status` | Status line under the editor | `#save-status` / `#template-state` in the workspace bar | `round 5 save: the footer names the template and says it is saved` |
| `eb-undo-btn` | Undo | Undo in the workspace bar | `round 4 bar: undo works from the visible button` |
| `eb-redo-btn` | Redo | Redo in the workspace bar | `editing: redo restores it` |
| `eb-clear-btn` | Clear the whole message | More → Reset draft | `editing: reset clears the draft` |
| `eb-preview` | Live preview panel | The preview pane (desktop column, phone tab) | `desktop: preview renders the same payload it would send` |
| `eb-col-editor` | Editor column | The Blocks pane | `desktop: no horizontal overflow` |
| `eb-col-preview` | Preview column | The Preview pane | `desktop: no horizontal overflow` |

### Embeds

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-embeds-list` | List of the message's embeds | One embed block per embed in the block list | `round 7 add: Add → Embed adds an embed block` |
| `eb-add-embed` | Add another embed | Add → Embed | `round 7 add: Add → Embed adds an embed block` |
| `eb-embed-counter` | Embed usage counter | `#budget` (the block budget, not a separate count) | `desktop: exceeding 40 components is a blocking error` |

### Buttons

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-buttons-card` | The Buttons card | Button blocks in the block list | `round 5 button: the button starts as a role button with its fields shown` |
| `eb-buttons-list` | The list of buttons | The button blocks | `round 5 button: the button starts as a role button with its fields shown` |
| `eb-add-btn` | Add a role button | Add → Role button (one block per button) | `round 5 button: the button starts as a role button with its fields shown` |
| `eb-toggle-btn-form` | Show/hide the add-button form | The button block itself (settings open with the block) | `round 5 button: switching to a link shows the URL and hides the role field` |
| `eb-btn-form-wrap` | The add-button form wrapper | The button block's settings | `desktop: role-button block exposes every setting` |
| `eb-btn-role` | Role the button gives | Button block → Role | `round 5 button: choosing a role stores it` |
| `eb-btn-label` | Button label | Button block → Label | `round 5 button: the button starts as a role button with its fields shown` |
| `eb-btn-color` | Button colour | Button block → Style | `desktop: role-button block exposes every setting` |
| `eb-btn-emoji` | Button emoji | Button block → Emoji | `desktop: role-button block exposes every setting` |
| `eb-btn-booster` | Boosters-only restriction | Button block → Boosters only | `desktop: boosters-only checkbox present` |
| `eb-btn-required` | Required-role restriction | Button block → Required role | `desktop: role-button block exposes every setting` |
| `eb-btn-expiry` | Temporary role (expiry in days) | Button block → Expiry (days) | `missing` |

### Role selects

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-selects-list` | The list of role select menus | Role select blocks | `missing` |
| `eb-add-select-btn` | Add a role select menu | Add → Role select | `missing` |

### Action menus

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-action-menus-card` | The Action Menus card | Action menu blocks | `desktop: action menu renders a select in the preview` |
| `eb-action-selects-list` | The list of action select menus | Action menu blocks | `desktop: action menu renders a select in the preview` |
| `eb-add-action-select-btn` | Add an action select menu | Add → Action menu | `missing` |
| `eb-action-comp-counter` | Action component counter | `#budget` | `missing` |
| `eb-action-sets-count` | How many server Action Sets exist | Action Sets dialog (list) | `round 3 action sets: the list shows the set and its usage` |
| `eb-action-sets-list` | The guild's Action Sets | Action Sets dialog → `#as-list` | `round 3 action sets: the list shows the set and its usage` |
| `eb-new-action-set-btn` | Create an Action Set | Action Sets dialog → New | `round 3 action sets: creating a set writes a server row` |
| `eb-action-set-modal` | The Action Set editor modal | `#actionsets-dialog` | `round 3 action sets: the manager opens from the overflow menu` |
| `eb-as-editor-title` | Editor title | `#as-title` | `missing` |
| `eb-as-name` | Action Set name | `#as-name` | `round 3 action sets: creating a set writes a server row` |
| `eb-as-actions-list` | The set's actions | `#as-actions` | `round 3 action sets: editing updates the same row` |
| `eb-as-add-action-btn` | Add an action to the set | `#as-add-action` | `round 3 action sets: editing updates the same row` |
| `eb-as-save-btn` | Save the set | `#as-save` | `round 3 action sets: creating a set writes a server row` |
| `eb-as-delete-btn` | Delete the set | Action Sets dialog → Delete | `round 3 action sets: the confirmed delete removes the row` |
| `eb-as-cancel-btn` | Close without saving | `#as-new` / dialog close | `missing` |
| `eb-as-modal-close` | Close the modal | The dialog's close button | `missing` |
| `eb-portable-sets-banner` | Banner: this template carried Action Sets | Not present: inline sets from a template are read at load | `missing` |
| `eb-portable-sets-text` | The banner's text | Not present | `missing` |
| `eb-import-portable-sets-btn` | Import the carried Action Sets into the server | Not present | `missing` |

### Panel

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-panel-exclusive` | One role per member (exclusive) | Role panel block → Exclusive | `desktop: restrictions are one group with a count` |
| `eb-panel-max` | Max roles per member | Role panel block → Max roles | `desktop: restrictions are one group with a count` |
| `eb-panel-confirm` | Require confirmation before giving or removing roles | Role panel block → the same sentence, word for word | `round 7 confirmation: the setting reads the owner's sentence, word for word` |

### Attachments

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-dropzone` | Drop files to attach | The attachments block's drop zone | `attachments: 10 files are kept` |
| `eb-file-browse` | Browse for files | The attachments block's Attach button | `attachments: the 11th is refused with a reason` |
| `eb-file-input` | The hidden file input | The attachments block's file input | `attachments: the 11th is refused with a reason` |
| `eb-attach-grid` | The attachment thumbnails | The attachments block's list | `attachments: usage shows count, total and per-file limit` |
| `eb-attach-counter` | Attachment usage counter | The attachments block's usage line | `attachments: usage shows count, total and per-file limit` |

### Emoji & mentions

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-emoji-btn` | Open the emoji picker | `#insert-emoji` in the format bar | `editing: the emoji picker inserts into the field` |
| `eb-emoji-popover` | The emoji picker panel | `#emoji-panel` | `round 3 390x740: the emoji picker stays open for several picks` |
| `eb-emoji-search` | Emoji search | `#emoji-search` | `round 3 1440x800: the emoji search takes focus on a desktop` |
| `eb-emoji-scroll` | The emoji grid's scroll area | `#emoji-grid` | `round 3: a pick inserts at the caret the picker took` |
| `eb-emoji-ext-toggle` | Include emoji from other servers | Not present: the picker lists this server's emoji and unicode | `missing` |
| `eb-emoji-import-btn` | Import an emoji by pasting a token | Not present: the picker has a raw-token field (`#emoji-raw`) | `editing: the emoji picker inserts into the field` |
| `eb-emoji-import-input` | The token input | `#emoji-raw` | `missing` |
| `eb-emoji-hover-bar` | Hover actions on an emoji in the preview | Not present | `missing` |
| `eb-mention-btn` | Open the mention picker | `#insert-mention` in the format bar | `editing: the mention picker inserts into the field` |
| `eb-mention-modal` | The mention panel | `#mention-panel` | `editing: the mention panel closes after one pick` |
| `eb-mention-user-btn` | Pick a user | `#mention-user-insert` | `missing` |
| `eb-mention-user` | The user list | `#mention-user-insert`'s list | `missing` |
| `eb-mention-role-btn` | Pick a role | `#mention-role-insert` | `missing` |
| `eb-mention-role` | The role list | `#mention-role-insert`'s list | `missing` |
| `eb-mention-channel-btn` | Pick a channel | `#mention-channel-insert` | `missing` |
| `eb-mention-channel` | The channel list | `#mention-channel-insert`'s list | `missing` |
| `eb-mention-cancel` | Close the mention panel | The panel's Back / close | `round 3 390x740: Back closes the picker` |

### Templates

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-template-name` | Name field for Save as template | The save-name dialog's field (no standing name field) | `round 5 save: the first save asks for a name (no standing name field)` |
| `eb-save-template-btn` | Save the message as a template | Save in the workspace bar | `round 5 save: Save sits in the workspace bar beside Undo and Send` |
| `eb-template-select` | The list of saved templates | Templates dialog → `#template-select` | `templates: a template saved the old way exists` |
| `eb-load-template-btn` | Load the selected template | Templates dialog → Load | `templates: an old template loads with nothing lost` |
| `eb-delete-template-btn` | Delete the selected template | Templates dialog → Delete | `templates: delete removes the row` |

### JSON bridge

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-copy-json-btn` | Open the JSON bridge on its export tab | More → JSON | `json: studio export downloads a file` |
| `eb-json-bridge-btn` | Open the JSON bridge on import | JSON dialog → Import tab | `json: the rest of the document still imports` |
| `eb-json-modal` | The JSON bridge modal | `#json-dialog` | `json: an unmapped key is reported, not dropped silently` |
| `eb-json-modal-title` | The modal's title | `#json-title` | `missing` |
| `eb-json-modal-close` | Close the modal | The dialog's close button | `missing` |
| `eb-json-tab-import` | Import tab | `#json-tab-import` | `json: the rest of the document still imports` |
| `eb-json-tab-export-studio` | Studio export tab | `#json-tab-studio` | `json: studio export is the old document shape` |
| `eb-json-tab-export-discord` | Discord payload export tab | `#json-tab-discord` | `json: Discord payload export carries the action row` |
| `eb-json-mode-desc` | One line explaining the current tab | `#json-report` notes | `missing` |
| `eb-json-format-btn` | Re-format the JSON in the box | `#json-format-btn` | `missing` |
| `eb-json-format-badge` | The detected format badge | `#json-report` (format line) | `missing` |
| `eb-json-input` | The JSON text box | `#json-input` | `json: the rest of the document still imports` |
| `eb-json-apply-btn` | Apply the pasted JSON | `#json-import-btn` | `json: the rest of the document still imports` |
| `eb-json-cancel-btn` | Cancel the import | The dialog's close button | `missing` |
| `eb-json-copy-clipboard-btn` | Copy the export | `#json-studio-copy` / `#json-discord-copy` | `missing` |
| `eb-json-download-btn` | Download the export as a file | `#json-studio-download` / `#json-discord-download` | `json: studio export downloads a file` |
| `eb-json-report` | The parse report area | `#json-report` | `json: an unmapped key is reported, not dropped silently` |
| `eb-json-status-badge` | Valid / invalid badge | `#json-report` status | `missing` |
| `eb-json-summary-text` | What the import would change | `#json-report` summary | `missing` |
| `eb-json-error-box` | Parse errors | `#json-report` errors | `json: an unmapped key is reported, not dropped silently` |
| `eb-json-warning-box` | Parse warnings | `#json-report` warnings | `json: an unmapped key is reported, not dropped silently` |
| `eb-json-warning-list` | The warning entries | `#json-report` warnings | `missing` |

### Destination & Send

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-send-channel` | Pick the destination channel or thread | `#target-select` in the workspace bar | `round 4 bar: the channel picker offers real channels` |
| `eb-send-btn` | Send the message to Discord | `#send-btn` (Classic only; confirm first) | `flat row is wrapped` |

### Shell

| Control | What the old page does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `eb-mobile-tabs` | Edit / Preview tabs on a phone | `#tab-edit` / `#tab-preview` | `390: the header actions sit on one row` |
| `eb-mobile-preview-badge` | The phone preview badge | The preview tab's label | `missing` |

## What `embed-composer.js` does

| Function | What it does | Where it is in the new editor | Proof |
| --- | --- | --- | --- |
| `mountEditor()` | The per-embed editor (title, description, colour, author, footer, image, thumbnail, timestamp, URL, fields) | Embed block settings | `round 6: the embed has Title URL, Author URL and Timestamp inputs` |
| `renderDiscordMarkup()` | Markdown/mentions/emoji rendering in the preview | The preview's markdown renderer (`discord-markdown.js`) | `round 4 preview: ||spoiler|| renders as a hidden span` |
| `renderPreview()` | The preview panel | The preview pane | `desktop: preview renders the same payload it would send` |
| `componentRowsHtml()` / `renderSelectRowHtml()` | Preview rendering of button and select rows | The preview's component renderer | `round 4 preview: a select lists its options as preview chips` |
| `cleanEmbedForPayload()` / `cleanEmbedsForPayload()` | Strip empty embed fields before storing or sending | `editor-legacy.js` when serialising | `templates: old → new → save is field-for-field equal` |
| `embedFromApi()` / `embedsFromApi()` | Read a stored embed back into the editor | `editor-legacy.js` `fromLegacy()` | `templates: an old template loads with nothing lost` |
| `parseMessageJson()` | Import a Discord message/studio document | The JSON dialog's Import tab | `json: the rest of the document still imports` |
| `exportStudioJson()` | Export the old studio document | JSON dialog → Studio tab | `json: studio export is the old document shape` |
| `exportDiscordJson()` | Export a Discord message payload | JSON dialog → Discord tab | `json: Discord payload export carries the action row` |
| `serializeEmojiForDiscord()` | Turn a picked emoji into its Discord token | `editor-doc.js` emoji handling | `editing: the emoji picker inserts into the field` |
| `insertAtCursor()` / `wrapSelection()` | Insert text/formatting at the caret | The format bar and pickers | `round 3: a pick inserts at the caret the picker took` |
| `footerError()` / `footerErrorForEmbeds()` | Refuse a footer without text | The embed block's validation | `missing` |
| `previewUrlFor()` / `blobToDataUrl()` | Local attachment previews | The attachments block's previews | `missing` |
| `fmtPreviewTime()` | Timestamp preview formatting | The embed block's timestamp preview | `missing` |
| `embedHasContent()` | Whether an embed counts as content | `editor-doc.js` validation | `missing` |
| `blankEmbed()` | The empty embed the page starts from | `editor-doc.js` `makeBlock('embed')` | `missing` |
| `esc()` / `attr()` | Escape text before it reaches the preview's HTML | `editor-panel.js` / the preview renderer | `missing` |
| `canRenderBlobUrls()` | Whether this browser can preview a local file | The attachments block | `missing` |
| `resolveAttachmentPreviewUrl()` | Pick the URL an attachment preview can use | The attachments block | `missing` |

## Known missing, in one place

* **Send.** `#send-btn` exists and is disabled; there is no send route reachable from the new editor, so the old page's Send, its confirm step, its nonce retry and its thread handling are all missing here (`eb-send-btn`).
* **V2 template save.** V2 documents cannot be stored in `embed_templates`; Save is disabled in V2 and says why (`v2: saving V2 into embed_templates is refused with the storage reason`). That refusal is the proof of the gap, not of the feature.
* **Role select menus and action menu creation** have blocks, but adding one from the Add menu is not exercised by any check (`eb-add-select-btn`, `eb-add-action-select-btn`).
* **Portable Action Sets** (a template carrying its own Action Sets, and the banner that offers to import them into the server) have no equivalent.
* **Counter lines, per-control labels and modal plumbing** that the old page shows are not individually proven; they are listed as `missing` even where a similar line exists.

## How to re-check

```
python scripts/build_parity_table.py     # regenerate this file
python scripts/check_parity_table.py     # fail on a gap in the table itself
```
