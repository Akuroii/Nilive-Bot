"""Generate `docs/nero-editor/09-parity-table.md` — the old page, row by row.

Every control in `dashboard/templates/manage/embedbuilder.html` (each `eb-*`
id) and every behaviour of `dashboard/static/js/embed-composer.js` gets one
row: what it does today, where it is in the new editor, and the check that
proves it. A row with `missing` in the proof column is unproven — which is the
honest answer for anything no test exercises.

The table is checked by `scripts/check_parity_table.py`, which fails if

  * an id in the old page has no row,
  * a row names a check that is not in the suite,
  * a row names a test file that does not exist.

Run:  python scripts/build_parity_table.py
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OLD = ROOT / "dashboard" / "templates" / "manage" / "embedbuilder.html"
COMPOSER = ROOT / "dashboard" / "static" / "js" / "embed-composer.js"
OUT = ROOT / "docs" / "nero-editor" / "09-parity-table.md"

M = "missing"

# ── the old page's controls ────────────────────────────────────────────────
# (area, id, what the old page does with it, where it is now, proof)
ROWS = [
    # content
    ("Content", "eb-content", "Message content textarea", "The text block (and each block's own text field)", "desktop: inline text edit reaches the serialized payload"),
    ("Content", "eb-content-counter", "Character count under the textarea", "`#writing-count` under the Blocks head", M),
    ("Content", "eb-comp-counter", "Component counter (buttons + selects + action menus)", "`#budget` beside the Blocks head", "desktop: exceeding 40 components is a blocking error"),
    ("Content", "eb-action-rows-status", "Action-row warning line", "`#problems` counter line", "round 5 problems: one compact line counts them"),
    ("Content", "eb-status", "Status line under the editor", "`#save-status` / `#template-state` in the workspace bar", "round 5 save: the footer names the template and says it is saved"),
    ("Content", "eb-undo-btn", "Undo", "Undo in the workspace bar", "round 4 bar: undo works from the visible button"),
    ("Content", "eb-redo-btn", "Redo", "Redo in the workspace bar", "editing: redo restores it"),
    ("Content", "eb-clear-btn", "Clear the whole message", "More → Reset draft", "editing: reset clears the draft"),
    ("Content", "eb-preview", "Live preview panel", "The preview pane (desktop column, phone tab)", "desktop: preview renders the same payload it would send"),
    ("Content", "eb-col-editor", "Editor column", "The Blocks pane", "desktop: no horizontal overflow"),
    ("Content", "eb-col-preview", "Preview column", "The Preview pane", "desktop: no horizontal overflow"),

    # embeds
    ("Embeds", "eb-embeds-list", "List of the message's embeds", "One embed block per embed in the block list", "round 7 add: Add → Embed adds an embed block"),
    ("Embeds", "eb-add-embed", "Add another embed", "Add → Embed", "round 7 add: Add → Embed adds an embed block"),
    ("Embeds", "eb-embed-counter", "Embed usage counter", "`#budget` (the block budget, not a separate count)", "desktop: exceeding 40 components is a blocking error"),

    # buttons
    ("Buttons", "eb-buttons-card", "The Buttons card", "Button blocks in the block list", "round 5 button: the button starts as a role button with its fields shown"),
    ("Buttons", "eb-buttons-list", "The list of buttons", "The button blocks", "round 5 button: the button starts as a role button with its fields shown"),
    ("Buttons", "eb-add-btn", "Add a role button", "Add → Role button (one block per button)", "round 5 button: the button starts as a role button with its fields shown"),
    ("Buttons", "eb-toggle-btn-form", "Show/hide the add-button form", "The button block itself (settings open with the block)", "round 5 button: switching to a link shows the URL and hides the role field"),
    ("Buttons", "eb-btn-form-wrap", "The add-button form wrapper", "The button block's settings", "desktop: role-button block exposes every setting"),
    ("Buttons", "eb-btn-role", "Role the button gives", "Button block → Role", "round 5 button: choosing a role stores it"),
    ("Buttons", "eb-btn-label", "Button label", "Button block → Label", "round 5 button: the button starts as a role button with its fields shown"),
    ("Buttons", "eb-btn-color", "Button colour", "Button block → Style", "desktop: role-button block exposes every setting"),
    ("Buttons", "eb-btn-emoji", "Button emoji", "Button block → Emoji", "desktop: role-button block exposes every setting"),
    ("Buttons", "eb-btn-booster", "Boosters-only restriction", "Button block → Boosters only", "desktop: boosters-only checkbox present"),
    ("Buttons", "eb-btn-required", "Required-role restriction", "Button block → Required role", "desktop: role-button block exposes every setting"),
    ("Buttons", "eb-btn-expiry", "Temporary role (expiry in days)", "Button block → Expiry (days)", M),

    # role select menus
    ("Role selects", "eb-selects-list", "The list of role select menus", "Role select blocks", M),
    ("Role selects", "eb-add-select-btn", "Add a role select menu", "Add → Role select", M),

    # action menus + action sets
    ("Action menus", "eb-action-menus-card", "The Action Menus card", "Action menu blocks", "desktop: action menu renders a select in the preview"),
    ("Action menus", "eb-action-selects-list", "The list of action select menus", "Action menu blocks", "desktop: action menu renders a select in the preview"),
    ("Action menus", "eb-add-action-select-btn", "Add an action select menu", "Add → Action menu", M),
    ("Action menus", "eb-action-comp-counter", "Action component counter", "`#budget`", M),
    ("Action menus", "eb-action-sets-count", "How many server Action Sets exist", "Action Sets dialog (list)", "round 3 action sets: the list shows the set and its usage"),
    ("Action menus", "eb-action-sets-list", "The guild's Action Sets", "Action Sets dialog → `#as-list`", "round 3 action sets: the list shows the set and its usage"),
    ("Action menus", "eb-new-action-set-btn", "Create an Action Set", "Action Sets dialog → New", "round 3 action sets: creating a set writes a server row"),
    ("Action menus", "eb-action-set-modal", "The Action Set editor modal", "`#actionsets-dialog`", "round 3 action sets: the manager opens from the overflow menu"),
    ("Action menus", "eb-as-editor-title", "Editor title", "`#as-title`", M),
    ("Action menus", "eb-as-name", "Action Set name", "`#as-name`", "round 3 action sets: creating a set writes a server row"),
    ("Action menus", "eb-as-actions-list", "The set's actions", "`#as-actions`", "round 3 action sets: editing updates the same row"),
    ("Action menus", "eb-as-add-action-btn", "Add an action to the set", "`#as-add-action`", "round 3 action sets: editing updates the same row"),
    ("Action menus", "eb-as-save-btn", "Save the set", "`#as-save`", "round 3 action sets: creating a set writes a server row"),
    ("Action menus", "eb-as-delete-btn", "Delete the set", "Action Sets dialog → Delete", "round 3 action sets: the confirmed delete removes the row"),
    ("Action menus", "eb-as-cancel-btn", "Close without saving", "`#as-new` / dialog close", M),
    ("Action menus", "eb-as-modal-close", "Close the modal", "The dialog's close button", M),
    ("Action menus", "eb-portable-sets-banner", "Banner: this template carried Action Sets", "Not present: inline sets from a template are read at load", M),
    ("Action menus", "eb-portable-sets-text", "The banner's text", "Not present", M),
    ("Action menus", "eb-import-portable-sets-btn", "Import the carried Action Sets into the server", "Not present", M),

    # panel settings
    ("Panel", "eb-panel-exclusive", "One role per member (exclusive)", "Role panel block → Exclusive", "desktop: restrictions are one group with a count"),
    ("Panel", "eb-panel-max", "Max roles per member", "Role panel block → Max roles", "desktop: restrictions are one group with a count"),
    ("Panel", "eb-panel-confirm", "Require confirmation before giving or removing roles", "Role panel block → the same sentence, word for word", "round 7 confirmation: the setting reads the owner's sentence, word for word"),

    # attachments
    ("Attachments", "eb-dropzone", "Drop files to attach", "The attachments block's drop zone", "attachments: 10 files are kept"),
    ("Attachments", "eb-file-browse", "Browse for files", "The attachments block's Attach button", "attachments: the 11th is refused with a reason"),
    ("Attachments", "eb-file-input", "The hidden file input", "The attachments block's file input", "attachments: the 11th is refused with a reason"),
    ("Attachments", "eb-attach-grid", "The attachment thumbnails", "The attachments block's list", "attachments: usage shows count, total and per-file limit"),
    ("Attachments", "eb-attach-counter", "Attachment usage counter", "The attachments block's usage line", "attachments: usage shows count, total and per-file limit"),

    # emoji + mentions
    ("Emoji & mentions", "eb-emoji-btn", "Open the emoji picker", "`#insert-emoji` in the format bar", "editing: the emoji picker inserts into the field"),
    ("Emoji & mentions", "eb-emoji-popover", "The emoji picker panel", "`#emoji-panel`", "round 3 390x740: the emoji picker stays open for several picks"),
    ("Emoji & mentions", "eb-emoji-search", "Emoji search", "`#emoji-search`", "round 3 1440x800: the emoji search takes focus on a desktop"),
    ("Emoji & mentions", "eb-emoji-scroll", "The emoji grid's scroll area", "`#emoji-grid`", "round 3: a pick inserts at the caret the picker took"),
    ("Emoji & mentions", "eb-emoji-ext-toggle", "Include emoji from other servers", "Not present: the picker lists this server's emoji and unicode", M),
    ("Emoji & mentions", "eb-emoji-import-btn", "Import an emoji by pasting a token", "Not present: the picker has a raw-token field (`#emoji-raw`)", "editing: the emoji picker inserts into the field"),
    ("Emoji & mentions", "eb-emoji-import-input", "The token input", "`#emoji-raw`", M),
    ("Emoji & mentions", "eb-emoji-hover-bar", "Hover actions on an emoji in the preview", "Not present", M),
    ("Emoji & mentions", "eb-mention-btn", "Open the mention picker", "`#insert-mention` in the format bar", "editing: the mention picker inserts into the field"),
    ("Emoji & mentions", "eb-mention-modal", "The mention panel", "`#mention-panel`", "editing: the mention panel closes after one pick"),
    ("Emoji & mentions", "eb-mention-user-btn", "Pick a user", "`#mention-user-insert`", M),
    ("Emoji & mentions", "eb-mention-user", "The user list", "`#mention-user-insert`'s list", M),
    ("Emoji & mentions", "eb-mention-role-btn", "Pick a role", "`#mention-role-insert`", M),
    ("Emoji & mentions", "eb-mention-role", "The role list", "`#mention-role-insert`'s list", M),
    ("Emoji & mentions", "eb-mention-channel-btn", "Pick a channel", "`#mention-channel-insert`", M),
    ("Emoji & mentions", "eb-mention-channel", "The channel list", "`#mention-channel-insert`'s list", M),
    ("Emoji & mentions", "eb-mention-cancel", "Close the mention panel", "The panel's Back / close", "round 3 390x740: Back closes the picker"),

    # templates
    ("Templates", "eb-template-name", "Name field for Save as template", "The save-name dialog's field (no standing name field)", "round 5 save: the first save asks for a name (no standing name field)"),
    ("Templates", "eb-save-template-btn", "Save the message as a template", "Save in the workspace bar", "round 5 save: Save sits in the workspace bar beside Undo and Send"),
    ("Templates", "eb-template-select", "The list of saved templates", "Templates dialog → `#template-select`", "templates: a template saved the old way exists"),
    ("Templates", "eb-load-template-btn", "Load the selected template", "Templates dialog → Load", "templates: an old template loads with nothing lost"),
    ("Templates", "eb-delete-template-btn", "Delete the selected template", "Templates dialog → Delete", "templates: delete removes the row"),

    # json bridge
    ("JSON bridge", "eb-copy-json-btn", "Open the JSON bridge on its export tab", "More → JSON", "json: studio export downloads a file"),
    ("JSON bridge", "eb-json-bridge-btn", "Open the JSON bridge on import", "JSON dialog → Import tab", "json: the rest of the document still imports"),
    ("JSON bridge", "eb-json-modal", "The JSON bridge modal", "`#json-dialog`", "json: an unmapped key is reported, not dropped silently"),
    ("JSON bridge", "eb-json-modal-title", "The modal's title", "`#json-title`", M),
    ("JSON bridge", "eb-json-modal-close", "Close the modal", "The dialog's close button", M),
    ("JSON bridge", "eb-json-tab-import", "Import tab", "`#json-tab-import`", "json: the rest of the document still imports"),
    ("JSON bridge", "eb-json-tab-export-studio", "Studio export tab", "`#json-tab-studio`", "json: studio export is the old document shape"),
    ("JSON bridge", "eb-json-tab-export-discord", "Discord payload export tab", "`#json-tab-discord`", "json: Discord payload export carries the action row"),
    ("JSON bridge", "eb-json-mode-desc", "One line explaining the current tab", "`#json-report` notes", M),
    ("JSON bridge", "eb-json-format-btn", "Re-format the JSON in the box", "`#json-format-btn`", M),
    ("JSON bridge", "eb-json-format-badge", "The detected format badge", "`#json-report` (format line)", M),
    ("JSON bridge", "eb-json-input", "The JSON text box", "`#json-input`", "json: the rest of the document still imports"),
    ("JSON bridge", "eb-json-apply-btn", "Apply the pasted JSON", "`#json-import-btn`", "json: the rest of the document still imports"),
    ("JSON bridge", "eb-json-cancel-btn", "Cancel the import", "The dialog's close button", M),
    ("JSON bridge", "eb-json-copy-clipboard-btn", "Copy the export", "`#json-studio-copy` / `#json-discord-copy`", M),
    ("JSON bridge", "eb-json-download-btn", "Download the export as a file", "`#json-studio-download` / `#json-discord-download`", "json: studio export downloads a file"),
    ("JSON bridge", "eb-json-report", "The parse report area", "`#json-report`", "json: an unmapped key is reported, not dropped silently"),
    ("JSON bridge", "eb-json-status-badge", "Valid / invalid badge", "`#json-report` status", M),
    ("JSON bridge", "eb-json-summary-text", "What the import would change", "`#json-report` summary", M),
    ("JSON bridge", "eb-json-error-box", "Parse errors", "`#json-report` errors", "json: an unmapped key is reported, not dropped silently"),
    ("JSON bridge", "eb-json-warning-box", "Parse warnings", "`#json-report` warnings", "json: an unmapped key is reported, not dropped silently"),
    ("JSON bridge", "eb-json-warning-list", "The warning entries", "`#json-report` warnings", M),

    # destination + send
    ("Destination & Send", "eb-send-channel", "Pick the destination channel or thread", "`#target-select` in the workspace bar", "round 4 bar: the channel picker offers real channels"),
    ("Destination & Send", "eb-send-btn", "Send the message to Discord", "`#send-btn`: present, disabled, no route", M),

    # shell
    ("Shell", "eb-mobile-tabs", "Edit / Preview tabs on a phone", "`#tab-edit` / `#tab-preview`", "390: the header actions sit on one row"),
    ("Shell", "eb-mobile-preview-badge", "The phone preview badge", "The preview tab's label", M),
]

# ── embed-composer.js behaviours ───────────────────────────────────────────
COMPOSER_ROWS = [
    ("`mountEditor()`", "The per-embed editor (title, description, colour, author, footer, image, thumbnail, timestamp, URL, fields)", "Embed block settings", "round 6: the embed has Title URL, Author URL and Timestamp inputs"),
    ("`renderDiscordMarkup()`", "Markdown/mentions/emoji rendering in the preview", "The preview's markdown renderer (`discord-markdown.js`)", "round 4 preview: ||spoiler|| renders as a hidden span"),
    ("`renderPreview()`", "The preview panel", "The preview pane", "desktop: preview renders the same payload it would send"),
    ("`componentRowsHtml()` / `renderSelectRowHtml()`", "Preview rendering of button and select rows", "The preview's component renderer", "round 4 preview: a select lists its options as preview chips"),
    ("`cleanEmbedForPayload()` / `cleanEmbedsForPayload()`", "Strip empty embed fields before storing or sending", "`editor-legacy.js` when serialising", "templates: old → new → save is field-for-field equal"),
    ("`embedFromApi()` / `embedsFromApi()`", "Read a stored embed back into the editor", "`editor-legacy.js` `fromLegacy()`", "templates: an old template loads with nothing lost"),
    ("`parseMessageJson()`", "Import a Discord message/studio document", "The JSON dialog's Import tab", "json: the rest of the document still imports"),
    ("`exportStudioJson()`", "Export the old studio document", "JSON dialog → Studio tab", "json: studio export is the old document shape"),
    ("`exportDiscordJson()`", "Export a Discord message payload", "JSON dialog → Discord tab", "json: Discord payload export carries the action row"),
    ("`serializeEmojiForDiscord()`", "Turn a picked emoji into its Discord token", "`editor-doc.js` emoji handling", "editing: the emoji picker inserts into the field"),
    ("`insertAtCursor()` / `wrapSelection()`", "Insert text/formatting at the caret", "The format bar and pickers", "round 3: a pick inserts at the caret the picker took"),
    ("`footerError()` / `footerErrorForEmbeds()`", "Refuse a footer without text", "The embed block's validation", M),
    ("`previewUrlFor()` / `blobToDataUrl()`", "Local attachment previews", "The attachments block's previews", M),
    ("`fmtPreviewTime()`", "Timestamp preview formatting", "The embed block's timestamp preview", M),
    ("`embedHasContent()`", "Whether an embed counts as content", "`editor-doc.js` validation", M),
    ("`blankEmbed()`", "The empty embed the page starts from", "`editor-doc.js` `makeBlock('embed')`", M),
    ("`esc()` / `attr()`", "Escape text before it reaches the preview's HTML", "`editor-panel.js` / the preview renderer", M),
    ("`canRenderBlobUrls()`", "Whether this browser can preview a local file", "The attachments block", M),
    ("`resolveAttachmentPreviewUrl()`", "Pick the URL an attachment preview can use", "The attachments block", M),
]


def render() -> str:
    old_ids = sorted(set(re.findall(r'id="(eb-[a-z0-9-]+)"', OLD.read_text(encoding="utf-8"))))
    known = {row[1] for row in ROWS}
    missing_rows = [i for i in old_ids if i not in known]
    extra_rows = [i for i in known if i not in old_ids]
    assert not missing_rows, f"controls with no row: {missing_rows}"
    assert not extra_rows, f"rows for controls the page does not have: {extra_rows}"

    lines = [
        "# Parity table — the old page, control by control",
        "",
        "Every control in `dashboard/templates/manage/embedbuilder.html` (all {n} `eb-*` ids)"
        " and every behaviour of `dashboard/static/js/embed-composer.js`, with the one question"
        " that matters: **where is it in the new editor, and what proves it?**".replace("{n}", str(len(old_ids))),
        "",
        "The rule this table is written under: **a row whose proof column is `missing` is"
        " missing.** A control that exists in the new editor but is not exercised by a check is"
        " listed as `missing`, not as done. The table is generated from the old page itself and"
        " checked by `scripts/check_parity_table.py`, which fails if a control has no row, if a"
        " row cites a check the suite does not contain, or if it cites a test file that does not"
        " exist.",
        "",
        "Proof names come from `prototype/nero-editor/tests/test_preview.py` (the browser suite,"
        " 435 checks) or from a pytest file that runs on both branches. The suite drives the"
        " preview launcher, so it runs on the work branch only — the PR branch states that in"
        " its description.",
        "",
        f"Summary: **{len(ROWS) - sum(1 for r in ROWS if r[4] == M)} of {len(ROWS)}** old-page controls"
        f" are proven here; **{sum(1 for r in ROWS if r[4] == M)}** are missing. Of the composer"
        f" behaviours, **{len(COMPOSER_ROWS) - sum(1 for r in COMPOSER_ROWS if r[3] == M)} of"
        f" {len(COMPOSER_ROWS)}** are proven.",
        "",
        "## The old page's controls",
        "",
    ]
    area = None
    for row_area, cid, what, where, proof in ROWS:
        if row_area != area:
            lines += ["", f"### {row_area}", "",
                      "| Control | What the old page does | Where it is in the new editor | Proof |",
                      "| --- | --- | --- | --- |"]
            area = row_area
        proof_cell = f"`missing`" if proof == M else f"`{proof}`"
        lines.append(f"| `{cid}` | {what} | {where} | {proof_cell} |")

    lines += ["", "## What `embed-composer.js` does", "",
              "| Function | What it does | Where it is in the new editor | Proof |",
              "| --- | --- | --- | --- |"]
    for name, what, where, proof in COMPOSER_ROWS:
        proof_cell = f"`missing`" if proof == M else f"`{proof}`"
        lines.append(f"| {name} | {what} | {where} | {proof_cell} |")

    lines += [
        "",
        "## Known missing, in one place",
        "",
        "* **Send.** `#send-btn` exists and is disabled; there is no send route reachable from the"
        " new editor, so the old page's Send, its confirm step, its nonce retry and its thread"
        " handling are all missing here (`eb-send-btn`).",
        "* **V2 template save.** V2 documents cannot be stored in `embed_templates`; Save is"
        " disabled in V2 and says why (`v2: saving V2 into embed_templates is refused with the"
        " storage reason`). That refusal is the proof of the gap, not of the feature.",
        "* **Role select menus and action menu creation** have blocks, but adding one from the Add"
        " menu is not exercised by any check (`eb-add-select-btn`, `eb-add-action-select-btn`).",
        "* **Portable Action Sets** (a template carrying its own Action Sets, and the banner that"
        " offers to import them into the server) have no equivalent.",
        "* **Counter lines, per-control labels and modal plumbing** that the old page shows are"
        " not individually proven; they are listed as `missing` even where a similar line exists.",
        "",
        "## How to re-check",
        "",
        "```",
        "python scripts/build_parity_table.py     # regenerate this file",
        "python scripts/check_parity_table.py     # fail on a gap in the table itself",
        "```",
        "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    OUT.write_text(render(), encoding="utf-8")
    print("wrote", OUT.relative_to(ROOT))
