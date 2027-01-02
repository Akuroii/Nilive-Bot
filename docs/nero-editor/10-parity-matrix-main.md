# Parity matrix: Classic vs Message Editor

Evidence: `scripts/verify_message_editor_browser.py` on real Flask routes with a temp database; Discord and some lookups are faked; desktop Chromium (one phone-width check). Each check named below passed in the last run.

Controls: 103. verified 100, approved exception 3, partial 0, unverified 0, not ported 0.

| Control | Classic behaviour | Status | Evidence |
| --- | --- | --- | --- |
| `eb-content` | Message content textarea | verified | `text reaches Discord` |
| `eb-content-counter` | Character count under the textarea | verified | `content-counter` |
| `eb-comp-counter` | Component counter (buttons + selects + action menus) | verified | `component budget counts` |
| `eb-action-rows-status` | Action-row warning line | verified | `budget shows action rows and embeds` |
| `eb-status` | Status line under the editor | exception (approved) | `send success and failure are both reported` — Classic keeps a status line ("✅ Sent!"); the editor shows a short toast. Approved by the owner |
| `eb-undo-btn` | Undo | verified | `undo and redo` |
| `eb-redo-btn` | Redo | verified | `undo and redo` |
| `eb-clear-btn` | Clear the whole message | verified | `reset draft clears` |
| `eb-preview` | Live preview panel | verified | `side by side` |
| `eb-col-editor` | Editor column | verified | `side by side` |
| `eb-col-preview` | Preview column | verified | `side by side` |
| `eb-embeds-list` | List of the message's embeds | verified | `embed image from an uploaded file` |
| `eb-add-embed` | Add another embed | verified | `embed image from an uploaded file` |
| `eb-embed-counter` | Embed usage counter | verified | `budget shows action rows and embeds` |
| `eb-buttons-card` | The Buttons card | verified | `send: role button` |
| `eb-buttons-list` | The list of buttons | verified | `send: role button` |
| `eb-add-btn` | Add a role button | verified | `send: role button` |
| `eb-toggle-btn-form` | Show/hide the add-button form | verified | `send: role button` |
| `eb-btn-form-wrap` | The add-button form wrapper | verified | `send: role button` |
| `eb-btn-role` | Role the button gives | verified | `send: role button` |
| `eb-btn-label` | Button label | verified | `button label, emoji, colour, booster, required role persisted` |
| `eb-btn-color` | Button colour | verified | `button label, emoji, colour, booster, required role persisted` |
| `eb-btn-emoji` | Button emoji | verified | `button label, emoji, colour, booster, required role persisted` |
| `eb-btn-booster` | Boosters-only restriction | verified | `button label, emoji, colour, booster, required role persisted` |
| `eb-btn-required` | Required-role restriction | verified | `button label, emoji, colour, booster, required role persisted` |
| `eb-btn-expiry` | Temporary role (expiry in days) | verified | `button expiry reaches the database` |
| `eb-selects-list` | The list of role select menus | verified | `role select menu added and sent` |
| `eb-add-select-btn` | Add a role select menu | verified | `role select menu added and sent` |
| `eb-action-menus-card` | The Action Menus card | verified | `action menu block can be added`; `action menu after import` |
| `eb-action-selects-list` | The list of action select menus | verified | `action menu block can be added`; `action menu after import` |
| `eb-add-action-select-btn` | Add an action select menu | verified | `action menu block can be added`; `action menu after import` |
| `eb-action-comp-counter` | Action component counter | verified | `component budget counts` |
| `eb-action-sets-count` | How many server Action Sets exist | verified | `action set create and edit` |
| `eb-action-sets-list` | The guild's Action Sets | verified | `action set create and edit` |
| `eb-new-action-set-btn` | Create an Action Set | verified | `action set create and edit` |
| `eb-action-set-modal` | The Action Set editor modal | verified | `action set create and edit` |
| `eb-as-editor-title` | Editor title | verified | `action set dialog title and close` — closed with Escape; close button itself not clicked |
| `eb-as-name` | Action Set name | verified | `action set create and edit` |
| `eb-as-actions-list` | The set's actions | verified | `action set create and edit` |
| `eb-as-add-action-btn` | Add an action to the set | verified | `a second action can be added` |
| `eb-as-save-btn` | Save the set | verified | `action set create and edit` |
| `eb-as-delete-btn` | Delete the set | verified | `action set delete` |
| `eb-as-cancel-btn` | Close without saving | verified | `Action Sets Close button` |
| `eb-as-modal-close` | Close the modal | verified | `Action Sets Close button` |
| `eb-portable-sets-banner` | Banner: this template carried Action Sets | verified | `banner that stays until saved` |
| `eb-portable-sets-text` | The banner's text | verified | `banner that stays until saved` |
| `eb-import-portable-sets-btn` | Import the carried Action Sets into the server | verified | `import creates a server Action Set` |
| `eb-panel-exclusive` | One role per member (exclusive) | verified | `panel exclusive, max, confirm persisted` |
| `eb-panel-max` | Max roles per member | verified | `panel exclusive, max, confirm persisted` |
| `eb-panel-confirm` | Require confirmation before giving or removing roles | verified | `panel exclusive, max, confirm persisted` |
| `eb-dropzone` | Drop files to attach | verified | `dropping a file adds it` |
| `eb-file-browse` | Browse for files | verified | `Choose files adds a file` |
| `eb-file-input` | The hidden file input | verified | `attachment added and previewed`; `attachment send` |
| `eb-attach-grid` | The attachment thumbnails | verified | `attachment added and previewed`; `attachment send` |
| `eb-attach-counter` | Attachment usage counter | verified | `attachment usage counter` |
| `eb-emoji-btn` | Open the emoji picker | verified | `emoji search filters` |
| `eb-emoji-popover` | The emoji picker panel | verified | `every standard emoji Classic offers`; `frequently used emoji comes first`; `application emojis are listed` |
| `eb-emoji-search` | Emoji search | verified | `emoji search filters`; `emoji search by Classic's category` |
| `eb-emoji-scroll` | The emoji grid's scroll area | verified | `every standard emoji Classic offers`; `frequently used emoji comes first`; `application emojis are listed` |
| `eb-emoji-ext-toggle` | Include emoji from other servers | verified | `emoji from other servers listed` |
| `eb-emoji-import-btn` | Import an emoji by pasting a token | verified | `emoji import reports success` — import endpoint stubbed |
| `eb-emoji-import-input` | The token input | verified | `emoji import reports success` — import endpoint stubbed |
| `eb-emoji-hover-bar` | Hover actions on an emoji in the preview | verified | `hovering an emoji` |
| `eb-mention-btn` | Open the mention picker | verified | `mention insert user` |
| `eb-mention-modal` | The mention panel | verified | `mention insert user` |
| `eb-mention-user-btn` | Pick a user | verified | `mention insert user` |
| `eb-mention-user` | The user list | verified | `mention insert user` |
| `eb-mention-role-btn` | Pick a role | verified | `mention insert role` |
| `eb-mention-role` | The role list | verified | `mention insert role` |
| `eb-mention-channel-btn` | Pick a channel | verified | `mention insert channel` |
| `eb-mention-channel` | The channel list | verified | `mention insert channel` |
| `eb-mention-cancel` | Close the mention panel | verified | `closing the mention panel` |
| `eb-template-name` | Name field for Save as template | verified | `template save` |
| `eb-save-template-btn` | Save the message as a template | verified | `template save` |
| `eb-template-select` | The list of saved templates | verified | `portable Action Set is offered` |
| `eb-load-template-btn` | Load the selected template | verified | `portable Action Set is offered` |
| `eb-delete-template-btn` | Delete the selected template | verified | `template delete` |
| `eb-copy-json-btn` | Open the JSON bridge on its export tab | verified | `unrecognised import leaves the draft` |
| `eb-json-bridge-btn` | Open the JSON bridge on import | verified | `unrecognised import leaves the draft` |
| `eb-json-modal` | The JSON bridge modal | verified | `unrecognised import leaves the draft` |
| `eb-json-modal-title` | The modal's title | verified | `JSON dialog title` |
| `eb-json-modal-close` | Close the modal | verified | `JSON Close button` |
| `eb-json-tab-import` | Import tab | verified | `unrecognised import leaves the draft` |
| `eb-json-tab-export-studio` | Studio export tab | verified | `JSON studio export copy`; `JSON discord export copy` |
| `eb-json-tab-export-discord` | Discord payload export tab | verified | `JSON studio export copy`; `JSON discord export copy` |
| `eb-json-mode-desc` | One line explaining the current tab | verified | `JSON tab descriptions` — wording is the editor’s own |
| `eb-json-format-btn` | Re-format the JSON in the box | verified | `JSON format button` |
| `eb-json-format-badge` | The detected format badge | verified | `JSON status and summary` — one status line instead of two badges and a summary |
| `eb-json-input` | The JSON text box | verified | `unrecognised import leaves the draft` |
| `eb-json-apply-btn` | Apply the pasted JSON | verified | `import asks before replacing a draft`; `an import can be undone`; `Classic draft import asks too`; `import into an empty draft does not ask` — asks like Classic, and also offers Undo |
| `eb-json-cancel-btn` | Cancel the import | verified | `JSON Close button` |
| `eb-json-copy-clipboard-btn` | Copy the export | verified | `JSON studio export copy`; `JSON discord export copy` |
| `eb-json-download-btn` | Download the export as a file | verified | `JSON studio download`; `JSON Discord download` |
| `eb-json-report` | The parse report area | verified | `invalid JSON reports an error` |
| `eb-json-status-badge` | Valid / invalid badge | verified | `JSON status and summary` — one status line instead of two badges and a summary |
| `eb-json-summary-text` | What the import would change | verified | `JSON status and summary` — one status line instead of two badges and a summary |
| `eb-json-error-box` | Parse errors | verified | `invalid JSON reports an error` |
| `eb-json-warning-box` | Parse warnings | exception (approved) | `JSON status and summary`; `lists what it could not map` — Classic truncates content over 2000 characters and warns in a box; the editor keeps all of it, says so on the status line, lists unmapped items, and blocks Send. Approved by the owner |
| `eb-json-warning-list` | The warning entries | exception (approved) | `JSON status and summary`; `lists what it could not map` — Classic truncates content over 2000 characters and warns in a box; the editor keeps all of it, says so on the status line, lists unmapped items, and blocks Send. Approved by the owner |
| `eb-send-channel` | Pick the destination channel or thread | verified | `send: text reaches Discord` — Discord mocked |
| `eb-send-btn` | Send the message to Discord | verified | `send: text reaches Discord` — Discord mocked |
| `eb-mobile-tabs` | Edit / Preview tabs on a phone | verified | `phone tabs switch panes` |
| `eb-mobile-preview-badge` | The phone preview badge | verified | `phone tab badge` |

## What Classic actually did (recorded by `scripts/observe_classic_behaviour.py`)

- eb-action-rows-status (empty): 0 / 5 Action Rows used
- eb-embed-counter: 1 / 10
- eb-attach-counter (empty): 0 / 10 · 0B / 100.00MiB total · 20.00MiB per file
- eb-mobile-preview-badge (empty, visible): False
- eb-dropzone: Drag files here, or browse
- eb-file-browse: opens the file chooser; counter then: 1 / 10 · 67B / 100.00MiB total · 20.00MiB per file
- eb-dropzone drop: counter then: 2 / 10 · 68B / 100.00MiB total · 20.00MiB per file
- eb-action-rows-status (one button): 1 / 5 Action Rows used
- eb-mobile-preview-badge (one button): 1b / 0r / 0a
- eb-emoji-hover-bar (idle): Pick an emoji…
- eb-emoji-hover-bar (hover): <span class="eb-emoji-hover-name" style="font-size:18px;">😀</span>
- eb-emoji-search by category 'animals': 45
- eb-mention-cancel: modal visible=False, content='hi'
- eb-json-modal-title: JSON Bridge — Import, Edit & Export
- eb-json-mode-desc (import): Paste raw JSON from Discord, Discohook, or Embed Generator to import into Nero Studio.
- eb-json-status-badge (empty box): Empty
- eb-json-status-badge (valid): Valid Payload
- eb-json-format-badge (valid): Discord / Embed Generator Message
- eb-json-summary-text: Embeds: 1 · Fields: 0 · Buttons: 0 · Role Menus: 0 · Total: 2 chars
- eb-json-warning-box (2100 chars): visible=True: content: Message content exceeded Discord limit of 2,000 characters and was truncated.
- eb-json-apply-btn with a warning, disabled: False
- eb-json-mode-desc (Export Studio JSON): Nero Studio JSON carries full state including Discord embeds, button roles, role select menus, action select menus, and portable Action Set definitions.
- eb-json-mode-desc (Export Discord Payload): Discord / Discohook payload format ready for bot API dispatch or webhook posting.
- eb-send-btn confirmation: Send this message to the selected destination (channel or thread) now? This cannot be undone.
- eb-status after send: '✅ Sent!', messages posted 1, page says:
- eb-as-add-action-btn: action rows 1 -> 2
- eb-portable-sets-banner (4 s after load): visible=True: 1 Action Set definition(s) from the loaded template/JSON are not yet saved on this server. Import them before sending.

## Checked outside the 103 rows

Standard emoji table (274), category search, frequently used list, application emojis, Classic draft import (read-only; half-filled embed fields that Classic would not send are not carried), separate undo steps.
