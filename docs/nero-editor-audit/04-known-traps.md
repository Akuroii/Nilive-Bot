# Stage A — known traps, verified on this HEAD

All checks below were run on `3426c8fa2c76b075e86a48455ae0651514666a05`
with `discord.py==2.7.1` from `requirements.txt`. Where a claim could not be
reproduced in this clone, it says so.

## 1. discord.py 2.7.1 cannot represent the V2 tree it accepts

```
$ python -c "from discord import ui; print(hasattr(ui,'Collapsible'), hasattr(ui,'Overflow'))"
False False
$ python -c "from discord import ui; print(sorted(n for n in dir(ui) if n in
  {'LayoutView','Container','Section','TextDisplay','MediaGallery','Separator','Thumbnail','File'}))"
['Container','File','LayoutView','MediaGallery','Section','Separator','TextDisplay','Thumbnail']
```

`LayoutView.from_message(message)` exists (`(message, *, timeout=180.0)`), but
anything it cannot model is lost on the round-trip: Collapsible and Overflow
have no classes at all, so V2 sending must use **raw REST JSON**, never
`LayoutView.from_message`. The prototype's payload keeps the component tree
as plain JSON for exactly this reason.

## 2. The send route's post-send PATCH rebuilds only Action Rows

`dashboard/api/embedbuilder.py:974-997`:

```python
patched_rows = []
for r_idx, chunk in enumerate(discord_payload.get("components", [])):
    new_row = {"type": 1, "components": []}       # ← every node becomes an Action Row
    …
patched_rows.append(new_row)
… json={"components": patched_rows}
```

A V2 message (`type: 17` containers, `type: 10` text, …) would be PATCHed into
a list of Action Rows and destroyed. Any V2 integration must branch before
this block (and must not PATCH at all when no `custom_id` needs a message id).

## 3. Action select `custom_id` needs the message id

- `utils/action_menus.py:78` — `build_action_select_custom_id(message_id, row_index)` → `act_sel_<message_id>_<row>`.
- `utils/action_menus.py:426` — `build_discord_action_select_rows(menus, *, message_id=None)`; without a message id it emits `act_sel_draft_<row>`.
- `dashboard/api/embedbuilder.py:988` — the only place the real id is applied is the post-send PATCH.

So the payload that leaves the browser is *not* the final component JSON for
action menus; the message id is required, and the same is true for role
buttons/selects (`rr_…_draft_…` → `rr_…_<msgId>_…`). A V2 send must keep that
rewrite, or bind by message id another way, without rebuilding the tree
(trap 2).

## 4. `/reactionrole` edits use a legacy `View` and would wipe a V2 layout

`cogs/reactionroles.py:912` and `:954`:

```python
await msg.edit(view=view)
```

`view` is built from `reaction_roles`/`reaction_role_selects` only
(`build_view`, line 615). Editing a V2 message this way replaces all
components with legacy Action Rows. V2 messages must be excluded (or rebuilt
from their stored JSON) before those commands can touch them.

## 5. `restore_views` has no per-message error handling

`cogs/reactionroles.py:603-613` loops every message and calls
`self.bot.add_view(view, message_id=message_id)` with no `try/except`; one
malformed or unstorable view aborts the loop, so later panels silently lose
their buttons after a restart. Same shape in `cogs/action_menus.py:501`.
A V2-aware restore must isolate failures per message.

## 6. `normalize_template_doc` treats a document without `content`/`embeds` as a legacy embed

`utils/shop_publisher.py:273-289`:

```python
if "embeds" not in doc and "content" not in doc:
    return {"content": "", "embeds": [deepcopy(doc)]}
```

A V2 template (`{"flags": 32768, "components": [...]}`) has neither key, so it
would be read as one legacy embed — and `cogs/embedbuilder.py:84-105` does the
same for `/embed_send`. V2 documents need an explicit discriminator
(`format: "v2"`) checked **before** this legacy fallback, in every reader:
the embed API, the shop publisher, and the bot cog.

## 7. `allowed_mentions` is never set on the send route

`grep -n allowed_mentions dashboard/api/embedbuilder.py` → no matches. The
route builds `discord_payload` from content/embeds/components/nonce/
attachments only, so Discord applies its default (parse everyone/roles/users):
a role-button panel or a V2 text that mentions `@everyone` pings on send.
By contrast `cogs/action_menus.py:30-58` sets `allowed_mentions` explicitly
for every bot reply. Any new send path must pass it explicitly; the prototype
payload deliberately contains no `content` additions that could mention.

## 8. Old editor on a phone: both panes until the first tap, and scroll is lost

`dashboard/templates/manage/embedbuilder.html:2524-2545` — `wireMobileTabs()`
only adds/removes `mobile-hidden` **inside the click handler**; nothing hides
a pane on load. `dashboard/static/css/embed-composer.css:952-970` shows the
tab bar and the two `mobile-hidden` rules, but no initial state, so both
columns render until the first tap. The handler does not record or restore
scroll, so switching tabs loses the position.

Caveat: the note that this was *measured* at `c8afe31` cannot be reproduced
here — that commit is not in this clone (`git cat-file -t c8afe31` →
`fatal: Not a valid object name`). The code above is the HEAD state and shows
the same defect by inspection.

## 9. Mobile layout was, and is, a width problem

The old page's editor column is a stack of cards with fixed inner grids
(`grid-template-columns:1fr 1fr` inline at lines 76, 119, 142, 1523…) and
narrow content under 360px. The prototype avoids fixed tracks
(`minmax(0, 1fr)` everywhere) and is asserted at 320px.

## 10. Two editors, one dataset

`/embed-builder` writes `embed_templates`, `reaction_roles`,
`reaction_role_selects`, `reaction_role_panels`, `rr_panels` and
`guild_settings_kv`; `/embed-builder/v2` writes only IndexedDB drafts. A new
UI must not fork the storage: the production plan keeps the same tables and
adds a `format` discriminator rather than a second set of tables.
