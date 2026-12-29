# Round 6 — templates must survive

> **Note on this branch.** The round notes below were written on
> `arena/c13682d3-nilive-bot`, which shipped a preview launcher (a throw-away
> database and an automatic reviewer session) so the editor could be reviewed
> without Discord OAuth. This branch removes that launcher; its mentions below
> are history, not what runs here. See `README.md` at the top of this folder.

The report from the owner was short and exact: a template whose embed carries
`url`, `timestamp` and `author.url` opened in the new editor, was saved, and
all three were **gone from the row**. The load only showed a warning, and Save
replaced the original row.

This round is about that. A template is the owner's data; the editor is a view
of it. Nothing the editor has no input for may disappear because someone
pressed Save.

## 1. Why it happened

Two separate losses, and the second one is why the first one was invisible:

| Where | What it did |
| --- | --- |
| `editor-legacy.js` `legacyEmbed()` | rebuilt each embed from a fixed list (`title`, `description`, `color`, `author{name,icon_url}`, `footer{text,icon_url}`, `image{url}`, `thumbnail{url}`, `fields`). `url`, `timestamp`, `author.url` and **any key nobody knows** were not in that list, so they never reached the document, and could not come back out. |
| `embedBlock()` / `buttonFromLegacy()` / `selectFromLegacy()` / `actionMenuFromLegacy()` | pushed those keys into `report.unmapped` — a *report*, not a carrier. The dialog warned, and then Save wrote the reduced document over the row. |

The server had the same shape of bug in a second place:
`POST /embedbuilder/template/save` rebuilt `doc` from a fixed key list
(`content`, `embeds`, `buttons`, `select_menus`, `panel_config`,
`action_select_menus`, `action_sets`), so a top-level key survived in the
browser but died at the server even when it was posted directly. And
`utils/action_menus.strip_internal_menu_fields()` rebuilt every Action Select
Menu with `min_values: 1, max_values: 1` and a fixed key list.

The audit script below prints the pre-fix behaviour on a real row:

```
old round trip: {"title":"Welcome","description":"hi","color":8150207,
                 "author":{"name":"Nero"},"footer":{"text":"f"},
                 "image":{"url":"https://x/i.png"}}
lost: url, timestamp, author.url, odd_key
```

## 2. How it is fixed: the row is the starting point, not the target

Every entity the bridge builds now remembers two things:

* `legacyRaw` — the JSON it was built from;
* `legacyBase` — the canonical legacy object it produced **at that moment**
  (`remember()` in `editor-legacy.js`).

Serializing starts from a copy of `legacyRaw` and walks the canonical keys:

```js
reapply(out, raw, base, canon)   // editor-legacy.js
```

* value untouched (`base[key] === canon[key]`), row has it → keep the **row's
  own representation** (a colour may stay `"blurple"`, an author may stay a
  string, a footer may stay `"Nero • 2026"`);
* value edited → write the canonical value;
* key the canonical form no longer has (the owner cleared the field) → delete;
* key the row never had and the editor never touched → do not invent it
  (this is what keeps a flat row flat and stops `buttons: []` appearing);
* a list the editor had to shorten (Discord's 10 embeds / 25 buttons / 5 rows)
  is **not** restored from the row — the guard in §4 catches it instead.

Those rules are applied at every level: document → embed → field, document →
button, document → select → option, document → action menu → menu option,
document → Action Set → action. Nested objects (`author`, `footer`, `image`,
`thumbnail`, `panel_config`) are merged key by key, so
`author.proxy_icon_url` survives an edit to `author.name`.

`schema_version` and `exported_at` are never invented for a row (a row that
never had them comes back without them); the **JSON export** still writes both,
because that file format always has.

## 3. Three fields that had no input now have one

| Field | Input | Stored as |
| --- | --- | --- |
| embed title URL | `Title URL` | `embeds[].url` |
| embed author URL | `Author URL` | `embeds[].author.url` |
| embed timestamp | `Timestamp` | `embeds[].timestamp` |

They are ordinary fields on the embed block (`titleUrl`, `authorUrl`,
`timestamp` in `editor-doc.js`), they are in `toPayload()` (so the preview and
the Developer panel show them), and the preview draws the title in link blue
and the timestamp next to the footer, the way Discord does.

## 4. What still cannot be preserved is never overwritten

Rather than trusting the bridge, loading a template **proves** the round trip:

```js
doc.legacyRaw = <the row as stored>;
doc.legacyBase = canonicalDocument(doc);
report.diff = diffLegacy(doc.legacyRaw, toLegacy(doc));   // empty = lossless
```

`report.blocked` is true when that diff is non-empty, or when a value is lost
outright (over the limits, an Action Set with an action type the editor cannot
edit, `guild_id` inside a set, a set no menu uses). Then:

* the footer says **`Template “x” · read-only here`** and the Save button turns
  to its blocked state;
* pressing Save (or Ctrl+S, or Save in the Templates dialog) opens the save
  dialog in **`Save as new`** mode: the reason, the suggested name (`x-2`), and
  the original row untouched. Typing the old name back is refused by name.

A row that survives is not flagged, so the normal Save → Save stays one press.

## 5. The row from before an overwrite is kept, without a schema change

`INSERT OR REPLACE` leaves nothing behind. The database keeps no history, and
this round is not allowed to touch the schema, so the copy lives in the browser
that did the overwriting (IndexedDB, its own record next to the draft):

* before **any** overwrite `writeTemplate()` fetches the row that is about to
  be replaced and stores it under the template's name (`saveRowBackup`);
* the Templates dialog shows `Restore previous` plus a line saying a copy from
  before the last save is held in this browser;
* restoring asks once (`Click Restore again…`), puts the row back through the
  same save route, and swaps the copy — so the same button flips back.

One copy per template name per browser: the next overwrite replaces it. That is
deliberate (a history list is a different feature with a different storage
story), and it is on the honest list.

## 6. The server keeps what it is given

`POST /embedbuilder/template/save` now starts from the request body and writes
the fields it owns *over* it:

```python
owned = {"name", "flat", "content", "embeds", "buttons", "select_menus", "panel_config"}
doc = {key: value for key, value in data.items() if key not in owned}
doc.update({...content/embeds/buttons/select_menus/panel_config...})
```

* **Action Select Menus** are stored as sent (after validation) instead of being
  rebuilt: `max_values`, `row_index` and unknown keys survive. `action_sets` is
  still a snapshot of the sets the menus reference — a template stays portable,
  with no `guild_id` in it. Unknown keys *inside* an action are kept
  (`utils/action_menus.sanitize_template_action_sets`).
* **`flat`** says "this template is one bare embed" (the shape very old
  `/embed_create` rows have). Such a row is stored bare again — no wrapper, so
  its shape never changes under the owner.
* **`GET /embedbuilder/template/<name>`** now returns three things:
  `template` (what the editor reads), `legacy_shape` (`flat` | `wrapped`) and
  `raw` (the row *as stored*). `raw` is what the lossless diff compares
  against, so adding a key to the read path cannot make the editor believe it
  lost something.

The old editor's payload is unchanged in effect: it sends no unknown keys, no
`flat`, and the route stores the same document it always did
(`tests/test_template_rows.py::test_old_editor_payload_is_unchanged`).

## 7. Proof

### 7.1 Field by field, from the database row

`scripts/test_nero_roundtrip.js` — **80 checks**, six fixtures as the database
holds them, each loaded and written straight back:

| Fixture | Shape | What it pins |
| --- | --- | --- |
| studio template | wrapped | `schema_version`, `exported_at`, content, embed with `url`/`timestamp`/`author.url`/`proxy_icon_url`/unknown key, button with an unknown key, select with `min_values: 2`, `panel_config` with an unknown key, action menu with a portable Action Set, unknown **row** key |
| flat single-embed row | flat | string `author`, string `footer`, string `image`, colour **name**, `url`, `timestamp`, unknown key |
| shop template | wrapped | `{{product.*}}` tokens in content, title, description, footer, image URL, field value and a link button's `url` |
| link buttons | wrapped | `color: "link"`, `does: "link"`, `url`, no role id |
| select with min/max | wrapped | `min_values: 2`, `max_values: 3` |
| action menus | wrapped | two menus, two portable Action Sets, `row_index`, an emoji option |

For each one: no `report.diff`, `toLegacy` is **byte-identical** to the row, all
leaf paths present, all values equal, and a second save is identical (no
drift). Then:

* editing one field changes **only** that path (`diffLegacy` names
  `embeds[0].title` and nothing else) while `url`, `timestamp`, `author.url`,
  `author.proxy_icon_url`, the unknown embed key, button key, row key, panel
  key and action key all stay;
* adding an author URL to a string-author row writes `author{name,url}` and
  keeps the colour name and the string footer/image;
* a row with 11 embeds or an uneditable action type is flagged
  `blocked`, with the diff naming `embeds[10]`;
* a row with an unused Action Set is flagged too, instead of being quietly
  reduced to the referenced sets.

### 7.2 The real page, the real routes

`prototype/nero-editor/tests/test_preview.py` `round6_suite` — **36 checks**
(part of the 390-check suite): seeds the owner's row through the API, loads it,
reads the three inputs back off the page, edits the title in the real field,
presses Ctrl+S, then reads the row out of the database and compares it field by
field; exercises the backup + two-step restore; does the same for a flat row;
reloads the page and checks the binding survived; and drives the blocked row
through the `Save as new` dialog (original untouched, new row created, binding
moves to the new name). Then the same templates dialog at 390 px.

Screenshots: `47-r6-kept-1440.png`, `48-r6-templates-1440.png`,
`49-r6-phone-390.png`.

### 7.3 The server contract

`tests/test_template_rows.py` — 5 tests: unknown top-level keys stored; a flat
row stored flat and reported as such; Action Select Menu `max_values`,
`row_index` and unknown keys stored as sent; the old editor's payload unchanged;
a broken row reported as unreadable and *not* rewritten.

Run:

```bash
node scripts/test_nero_legacy.js            # 71
node scripts/test_nero_roundtrip.js         # 80
.venv/bin/python -m pytest tests/test_template_rows.py -q
NERO_PREVIEW_PORT=8137 LD_LIBRARY_PATH=/tmp/nssstub \
  .venv/bin/python prototype/nero-editor/tests/test_preview.py   # 390
```

## 8. The audit script for the owner's database

`scripts/audit_template_roundtrip.py` runs every `embed_templates` row through
the same load → save round trip and lists each difference. It is **read-only by
construction**:

* the database is **copied** to a temporary directory first, and the copy is
  opened with SQLite's `mode=ro` URI (`file:…?mode=ro`), so there is no file
  handle that could write;
* the `-wal` / `-shm` sidecars are copied too, so the snapshot is complete;
* the input file's **size and mtime are compared before and after**; if they
  changed the script refuses to report rather than continue;
* the only things it writes are its own temporary files, deleted on exit.

```bash
python3 scripts/audit_template_roundtrip.py --db copy-of-nero.db
python3 scripts/audit_template_roundtrip.py --db copy-of-nero.db --guild 123 --json
```

Output is one line per row, then one line per difference, and the exit code is
1 if any row would change:

```
row   1  guild 1  “flat-welcome”  0.2 KB  ok  flat  (1 kept value(s))
row   2  guild 1  “roles-panel”   0.4 KB  ok  wrapped
2 row(s) checked, 2 survive, 0 would change
```

and on a row that cannot survive (here: 11 embeds):

```
row   1  guild 2  “too-many”  0.5 KB  DIFF  wrapped
    - embeds[10]  REMOVED  was {"title":"e10","description":"x"}
    ! embeds  Discord allows 10 embeds per message.
    ! (row)  This row cannot be written back exactly as it is stored.
1 row(s) checked, 0 survive, 1 would change
```

It needs `node` on the machine (the bridge is JavaScript; the check must run the
same code the page runs). Point it at a **copy** of the database — the script
never opens the original for writing, but a copy is also what the owner's
backup habit expects.

## 9. What changed, file by file

| File | Change |
| --- | --- |
| `editor-legacy.js` | `remember` / `reapply` / `mergeEntity` / `diffLegacy`; canonical serializers at every level; `legacyRaw`/`legacyBase`/`legacyShape` on the document; `report.kept` (no input, kept) vs `report.unmapped` (real loss) vs `report.blocked`; flat in/out; colour names understood |
| `editor-doc.js` | embed block gains `titleUrl`, `authorUrl`, `timestamp`; `embedWire()` carries them |
| `editor-app.js` | three new inputs; `stableJson` snapshots; `fetchRow`/`rowSurvives`/`writeTemplate` (guard + backup + `flat` + verified binding); `Save as new` dialog mode; `restoreTemplateRow`; `refreshTemplateBackup`; the JSON import report now shows kept values as kept |
| `editor-draft.js` | binding in its own record (`:binding`), row backups (`:row:<name>`), `loadDraft` returns the binding |
| `editor-preview.js` | linked title, timestamp beside the footer |
| `nero-editor.css` | link-blue title, stamp colour, phone rule for the status bar |
| `dashboard/api/embedbuilder.py` | save route passes unknown keys through, stores menus as sent, stores `flat`, keeps unreferenced sets portable; GET returns `legacy_shape` + `raw` |
| `utils/action_menus.py` | `sanitize_template_action_sets` keeps unknown keys inside an action |
| `scripts/test_nero_roundtrip.js` | new: 80 field-by-field row checks |
| `scripts/roundtrip_rows.js` | new: the node half of the audit script (reads a dump, prints differences) |
| `scripts/audit_template_roundtrip.py` | new: the read-only audit wrapper |
| `tests/test_template_rows.py` | new: the server contract |
| `prototype/nero-editor/tests/test_preview.py` | `round6_suite` (36 checks), `first_difference()` helper |

Nothing was removed: the old editor, `embed-composer.js`, the old routes'
behaviour and every earlier check are untouched, and `strip_internal_menu_fields`
is still there for the send path even though the template route no longer uses
it.

## 10. Honest gaps

1. **The kept copy is device-local.** `Restore previous` works in the browser
   that did the overwrite; a different browser, or a cleared site's data, has
   no copy. It is one copy per template name, not a history.
2. **The guard is only as good as the round trip.** It catches what the
   template row cannot give back (Discord's limits, action types the editor
   cannot edit, unused Action Sets, a `guild_id` in a set). It does not judge
   whether a row is *sensible* — a select menu Discord would reject is loaded,
   reported by Problems, and saved as-is.
3. **Action Set snapshots still keep only the sets a menu uses.** That is how
   the old route keeps templates portable and small; a row with an unused set is
   reported as read-only rather than silently trimmed.
4. **The audit script proves the shipped editor, not the running one.** Run it
   after a deploy; it reads `dashboard/static/js/embed/nero/*.js` from this
   checkout.
5. **The template line steps aside on phones.** With the draft `Restore
   previous draft` button showing, the 390 px status bar cannot hold both, so
   the template line is hidden (the Save button's colour still says saved vs
   unsaved). The owner's phone judgement covers whether that is the right
   trade.
6. **No phone test of the dialogs' wrapping.** The `Save as new` dialog and the
   Templates dialog were scripted at 1440 and the Templates dialog at 390; the
   blocked-row dialog was not opened at 390.
