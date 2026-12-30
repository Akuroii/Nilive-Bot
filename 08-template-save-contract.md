# The template-save contract — two editors, one route

`POST /api/embedbuilder/template/save` is old: it was written for
`dashboard/templates/manage/embedbuilder.html` and it is still that page's only
way to store a named template. The new block editor
(`/embed-builder/preview`) had to use the same route, because
`embed_templates` is the only place a template lives and both editors must read
each other's rows.

Round 6 made that route store whatever it was given, so that a row loaded into
the new editor could be written back without losing a field. That was the
wrong shape for a shared route: the old editor's requests started storing keys
they had never stored, and action menus stopped being normalised.

This is the fix. **The old editor's contract is the default. The new editor
asks for the other one with a header.**

| | Without `X-Nero-Editor: 1` | With `X-Nero-Editor: 1` |
| --- | --- | --- |
| Who sends it | `embedbuilder.html` (unchanged) | the new block editor |
| Document shape | `{content, embeds, buttons, select_menus, panel_config}` + `action_select_menus`/`action_sets` when there are menus | the same |
| Action menus | rebuilt by `validate_action_select_menus()` + `strip_internal_menu_fields()`: ids, `row_index`, limits, trimmed placeholder/label/value | **the same normalisation** |
| Unknown top-level keys in the request | dropped | dropped |
| Keys from the replaced row | dropped | **kept** |
| `guild_id` | never stored | never stored |
| `flat` | ignored (`main` has no such flag) | a bare-embed row stays bare |

Byte-for-byte equality with `main` is not argued, it is measured:
`tests/fixtures/embedbuilder_rows_from_main.json` was produced by running the
old editor's bodies against a worktree of `main`
(`3426c8fa2c76b075e86a48455ae0651514666a05`) and recording the exact text
stored in `embed_templates.data`, and
`tests/test_embedbuilder_old_editor_diff.py` re-runs the same bodies here and
compares the stored text, not a parsed dict.

## What "preserved" means

Preserved keys come from **the row this save replaces**, never from the
request:

```python
stored = _stored_template_doc(guild_id, name)     # the row as it is now
doc = _template_doc_from_request(guild_id, data)  # normalised, fixed key list
doc = _merge_preserved_keys(doc, stored)          # stored-only keys, builder wins
doc.pop("guild_id", None)                         # never, from either side
```

Consequences, spelled out because they are the point:

* a first save has nothing to preserve from, so both contracts store the same
  row (`test_a_first_save_has_nothing_to_preserve`);
* a key the request invents is never stored, even with the marker
  (`test_preserved_keys_come_from_the_row_not_the_request`);
* a normalised value the request disagrees with is not overridden by the row
  either — the server's value wins, and only keys the row had that the builder
  does not produce are added (`test_a_shape_the_server_owns_is_normalised_even_here`);
* `guild_id` cannot arrive from the request, from the stored row, or from an
  `action_sets` snapshot (`test_guild_id_is_never_stored_from_anywhere`);
* a bare-embed row keeps its extras inside the embed
  (`test_flat_row_stays_flat_and_keeps_the_row_s_extras`).

### What this costs

A row whose stored action menu was never normalised (an imported template with
`max_values: 2`, say) is normalised on its first save by the new editor. The
new editor's own round-trip guard (`rowSurvives()` in `editor-app.js`) runs
before the write and refuses to replace a row it cannot write back exactly,
offering a new name instead — so the row that would change is reported, not
silently rewritten.

## `sanitize_template_action_sets` is back to `main`'s version

Round 6 had also taught this function to keep extra keys on an action. That
changed behaviour for every caller, not just the new editor, so it is reverted
(`utils/action_menus.py` is identical to `main`).

Every caller, and why none of them changes behaviour now:

| Caller | What it does with the result |
| --- | --- |
| `dashboard/api/embedbuilder.py` `_template_doc_from_request()` (the save route) | validates the template's inline Action Sets before normalising the menus; only ids/names/actions survive, exactly as before |
| `dashboard/api/embedbuilder.py` `api_embedbuilder_get_template()` (the load route) | sanitises the `action_sets` in the `template` view; `raw` is now returned untouched, so an editor can see the row as it really is |
| `tests/test_action_select_menus.py` | calls it directly to check foreign `guild_id`s are stripped and unknown action types are refused |

`tests/test_action_set_sanitize.py` pins the function's output and walks the
source to prove those are still the only two callers in the application; if a
third appears, the test fails and the new caller has to be checked too.

## The second half: a new-editor row, sent by the old editor

`tests/test_embedbuilder_old_editor_diff.py` saves a template through the
marked path, loads it through `GET /embedbuilder/template/<name>` exactly as
`embedbuilder.html` does, builds the payload the old page builds on Send, and
posts it to `/api/embedbuilder/send` with Discord mocked at the `_req`
boundary. The assertion is on the JSON Discord would receive: content, embeds,
the nonce, and the action menu as one string-select row. That is the check
that the two editors agree about a stored row in the place an owner would feel
a disagreement.
