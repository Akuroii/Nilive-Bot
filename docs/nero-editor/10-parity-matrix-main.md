# Parity matrix: Classic vs Message Editor, evidence taken on `main` + this branch

Evidence: `scripts/verify_message_editor_browser.py` (real Flask routes, temp database, Discord mocked, desktop Chromium unless stated). Older proofs in `09-parity-table.md` were taken on another branch and are not counted here.

Controls: 103. verified 84, partial 6, unverified 12, not ported 1. Classic is NOT ready for retirement.

| Control | Classic behaviour | Status | Evidence |
| --- | --- | --- | --- |
| `eb-content` | Message content textarea | verified | `text reaches Discord` |
| `eb-content-counter` | Character count under the textarea | verified | `content-counter` |
| `eb-comp-counter` | Component counter (buttons + selects + action menus) | verified | `component budget counts` |
| `eb-action-rows-status` | Action-row warning line | partial | `sixth action row is reported` — import report only; live #problems row error not asserted |
| `eb-status` | Status line under the editor | partial | `save status line` — asserts text exists, not its wording |
| `eb-undo-btn` | Undo | verified | `undo and redo` |
| `eb-redo-btn` | Redo | verified | `undo and redo` |
| `eb-clear-btn` | Clear the whole message | verified | `reset draft clears` |
| `eb-preview` | Live preview panel | verified | `side by side` |
| `eb-col-editor` | Editor column | verified | `side by side` |
| `eb-col-preview` | Preview column | verified | `side by side` |
| `eb-embeds-list` | List of the message's embeds | verified | `embed image from an uploaded file` |
| `eb-add-embed` | Add another embed | verified | `embed image from an uploaded file` |
| `eb-embed-counter` | Embed usage counter | partial | `component budget counts` — shared budget line, no per-embed counter asserted |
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
| `eb-as-add-action-btn` | Add an action to the set | partial | `action set create and edit` — one action only |
| `eb-as-save-btn` | Save the set | verified | `action set create and edit` |
| `eb-as-delete-btn` | Delete the set | verified | `action set delete` |
| `eb-as-cancel-btn` | Close without saving | verified | `action set dialog title and close` — closed with Escape; close button itself not clicked |
| `eb-as-modal-close` | Close the modal | verified | `action set dialog title and close` — closed with Escape; close button itself not clicked |
| `eb-portable-sets-banner` | Banner: this template carried Action Sets | partial | `portable Action Set is offered` — a toast plus a dialog button, no persistent banner |
| `eb-portable-sets-text` | The banner's text | partial | `portable Action Set is offered` — a toast plus a dialog button, no persistent banner |
| `eb-import-portable-sets-btn` | Import the carried Action Sets into the server | verified | `import creates a server Action Set` |
| `eb-panel-exclusive` | One role per member (exclusive) | verified | `panel exclusive, max, confirm persisted` |
| `eb-panel-max` | Max roles per member | verified | `panel exclusive, max, confirm persisted` |
| `eb-panel-confirm` | Require confirmation before giving or removing roles | verified | `panel exclusive, max, confirm persisted` |
| `eb-dropzone` | Drop files to attach | unverified | present in code; no browser check |
| `eb-file-browse` | Browse for files | unverified | present in code; no browser check |
| `eb-file-input` | The hidden file input | verified | `attachment added and previewed`; `attachment send` |
| `eb-attach-grid` | The attachment thumbnails | verified | `attachment added and previewed`; `attachment send` |
| `eb-attach-counter` | Attachment usage counter | unverified | present in code; no browser check |
| `eb-emoji-btn` | Open the emoji picker | verified | `emoji search filters` |
| `eb-emoji-popover` | The emoji picker panel | verified | `emoji search filters` |
| `eb-emoji-search` | Emoji search | verified | `emoji search filters` |
| `eb-emoji-scroll` | The emoji grid's scroll area | verified | `emoji search filters` |
| `eb-emoji-ext-toggle` | Include emoji from other servers | verified | `emoji from other servers listed` |
| `eb-emoji-import-btn` | Import an emoji by pasting a token | verified | `emoji import reports success` — import endpoint stubbed |
| `eb-emoji-import-input` | The token input | verified | `emoji import reports success` — import endpoint stubbed |
| `eb-emoji-hover-bar` | Hover actions on an emoji in the preview | not ported | — |
| `eb-mention-btn` | Open the mention picker | verified | `mention insert user` |
| `eb-mention-modal` | The mention panel | verified | `mention insert user` |
| `eb-mention-user-btn` | Pick a user | verified | `mention insert user` |
| `eb-mention-user` | The user list | verified | `mention insert user` |
| `eb-mention-role-btn` | Pick a role | verified | `mention insert role` |
| `eb-mention-role` | The role list | verified | `mention insert role` |
| `eb-mention-channel-btn` | Pick a channel | verified | `mention insert channel` |
| `eb-mention-channel` | The channel list | verified | `mention insert channel` |
| `eb-mention-cancel` | Close the mention panel | unverified | — |
| `eb-template-name` | Name field for Save as template | verified | `template save` |
| `eb-save-template-btn` | Save the message as a template | verified | `template save` |
| `eb-template-select` | The list of saved templates | verified | `portable Action Set is offered` |
| `eb-load-template-btn` | Load the selected template | verified | `portable Action Set is offered` |
| `eb-delete-template-btn` | Delete the selected template | verified | `template delete` |
| `eb-copy-json-btn` | Open the JSON bridge on its export tab | verified | `unrecognised import leaves the draft` |
| `eb-json-bridge-btn` | Open the JSON bridge on import | verified | `unrecognised import leaves the draft` |
| `eb-json-modal` | The JSON bridge modal | verified | `unrecognised import leaves the draft` |
| `eb-json-modal-title` | The modal's title | unverified | wording and badges not asserted |
| `eb-json-modal-close` | Close the modal | verified | `JSON dialog closes` — Escape |
| `eb-json-tab-import` | Import tab | verified | `unrecognised import leaves the draft` |
| `eb-json-tab-export-studio` | Studio export tab | verified | `JSON studio export copy`; `JSON discord export copy` |
| `eb-json-tab-export-discord` | Discord payload export tab | verified | `JSON studio export copy`; `JSON discord export copy` |
| `eb-json-mode-desc` | One line explaining the current tab | unverified | wording and badges not asserted |
| `eb-json-format-btn` | Re-format the JSON in the box | verified | `JSON format button` |
| `eb-json-format-badge` | The detected format badge | unverified | wording and badges not asserted |
| `eb-json-input` | The JSON text box | verified | `unrecognised import leaves the draft` |
| `eb-json-apply-btn` | Apply the pasted JSON | verified | `unrecognised import leaves the draft` |
| `eb-json-cancel-btn` | Cancel the import | verified | `JSON dialog closes` — Escape |
| `eb-json-copy-clipboard-btn` | Copy the export | verified | `JSON studio export copy`; `JSON discord export copy` |
| `eb-json-download-btn` | Download the export as a file | verified | `JSON studio download` — Discord-tab download not clicked |
| `eb-json-report` | The parse report area | verified | `invalid JSON reports an error` |
| `eb-json-status-badge` | Valid / invalid badge | unverified | wording and badges not asserted |
| `eb-json-summary-text` | What the import would change | unverified | wording and badges not asserted |
| `eb-json-error-box` | Parse errors | verified | `invalid JSON reports an error` |
| `eb-json-warning-box` | Parse warnings | unverified | wording and badges not asserted |
| `eb-json-warning-list` | The warning entries | unverified | wording and badges not asserted |
| `eb-send-channel` | Pick the destination channel or thread | verified | `send: text reaches Discord` — Discord mocked |
| `eb-send-btn` | Send the message to Discord | verified | `send: text reaches Discord` — Discord mocked |
| `eb-mobile-tabs` | Edit / Preview tabs on a phone | verified | `phone tabs switch panes` |
| `eb-mobile-preview-badge` | The phone preview badge | unverified | — |

The 19 helper functions listed in `09-parity-table.md` are implementation detail, not controls, and are not re-graded here.
