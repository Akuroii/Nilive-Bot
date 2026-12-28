# Stage A — parity audit of the current `/embed-builder`

Tested tree: `main` at `3426c8fa2c76b075e86a48455ae0651514666a05`
(branch `arena/c13682d3-nilive-bot`, branched from that commit).
The old editor and its backend were **not modified** by this work.

Two editors exist today:

| Page | Entry point | State |
| --- | --- | --- |
| `/embed-builder` | `dashboard/templates/manage/embedbuilder.html` (3,106 lines) + `dashboard/static/js/embed-composer.js` (1,705 lines) | the editor owners use |
| `/embed-builder/v2` | `dashboard/templates/manage/message_builder.html` + `dashboard/static/js/embed/*` | phase-1 foundation; content + embeds only, not linked from navigation |

The tables below trace the **old** page only, because it is the one that has
to keep every capability. Route prefix is `/api` (`dashboard/api/__init__.py`);
all embed routes live in `dashboard/api/embedbuilder.py`.

## 1. Composition

| Old UI | Request | API → storage | Discord result | Prototype |
| --- | --- | --- | --- | --- |
| Message content textarea `#eb-content`, 2000-char counter, `@`+emoji insertion buttons | `payload_json.content` in multipart POST `/embedbuilder/send` (route line 327) | none (content is never stored for a send); templates store it as `data.content` | `content` field of the created message | **Text block.** Classic joins several text blocks with `\n`; V2 sends one `TextDisplay` per block |
| Embed list `#eb-embeds-list`: up to 10, title 256, description 4096, colour picker + 6 swatches, author name + icon URL, footer text + icon URL, image, thumbnail, 25 fields (name/value/inline), duplicate/delete | `payload_json.embeds[]` | template `data.embeds` | `embeds[]` on the message; 6000 chars across the message; `attachment://name` resolved server-side | **Embed block** with the same field set; V2 has no embeds — *Copy Classic to V2* turns each embed into a Container and lists what is lost |
| Attachment drop zone `#eb-dropzone` / `#eb-attach-grid`, 10 files, per-file limit from `/embedbuilder/upload-limit` (line 213), 100 MiB total, cloud upload with multipart fallback | multipart `files` + `payload_json.attachments` | **bytes are never persisted** (comment at route line 49–56); only the filename list travels in the payload | real file attachments on the message | **Attachments block**; the prototype stores bytes in IndexedDB so a refresh keeps them. Production must use the same cloud-upload route |

## 2. Role buttons and panels

| Old UI | Request | API → storage | Discord result | Prototype |
| --- | --- | --- | --- | --- |
| Button form: label, role picker, colour, emoji, **required role**, **expiry days**, **boosters only** (`eb-btn-label`, `eb-btn-role`, `eb-btn-color`, `eb-btn-emoji`, `eb-btn-required`, `eb-btn-expiry`, `eb-btn-booster`) | `payload_json.buttons[]` | after the message exists: `reaction_roles` rows (role, label, emoji, colour, booster_only, required_role_id, expiry_days, row/button index, custom_id) + `reaction_role_panels` + `rr_panels` | Action Rows of style-2 buttons, `custom_id` `rr_<roleId>_draft_<row>_<i>` at create time, rewritten to `rr_<roleId>_<messageId>_<row>_<i>` by the post-send PATCH (route lines 958–979) | **Role buttons block** with all seven settings plus per-button reordering |
| Panel modes: `#eb-panel-exclusive` (normal/exclusive), `#eb-panel-max` (max roles), `#eb-panel-confirm` (ask before granting) | `payload_json.panel_config` | `reaction_role_panels.exclusive / max_roles / require_confirmation`, mirrored into `rr_panels` | bot behaviour on button press (`cogs/reactionroles.py` `handle_role_toggle`: exclusive retires siblings, max_roles caps, confirmation shows a View) | **Panel mode / Max roles / Confirmation** in the same block |
| Role select form `#eb-add-select-btn`: placeholder + options (label, role, description, emoji, booster-only, required role, expiry) | `payload_json.select_menus[]` | `reaction_role_selects` + `reaction_role_select_options` (+ `reaction_role_expiry` rows for options with expiry) | one select per Action Row, `custom_id` `rr_sel_draft_<row>` → `rr_sel_<messageId>_<row>` | **Role select block**, same options |

## 3. Action Select Menus and Action Sets

| Old UI | Request | API → storage | Discord result | Prototype |
| --- | --- | --- | --- | --- |
| "＋ Action Select Menu" (`#eb-add-action-select-btn`), portable-set banner `#eb-portable-sets-banner` + "Import to This Server" | `payload_json.action_select_menus[]` (+ inline `action_sets` in templates) | `guild_settings_kv` binding per message (`action_menu_msg_kv_key`), Action Sets in `guild_settings_kv` (CRUD `/embedbuilder/action-sets`, lines 1049–1147) | select row, `custom_id` `act_sel_draft_<row>` → `act_sel_<messageId>_<row>` (`build_action_select_custom_id`) | **Action menu block**; option → Action Set binding shown inline |
| Action Set editor `#eb-new-action-set-btn` modal: name, actions (only `send_message`: message, public/ephemeral, allow role mentions; ≤10 actions) | `/embedbuilder/action-sets` POST/PUT | `guild_settings_kv`, guild-scoped, validated by `utils/action_menus.py` (`validate_action_set_payload`) | bot replies (public or ephemeral) with `allowed_mentions` derived from the action, via `cogs/action_menus.py` | **Action Sets editor** inside the menu block: name, message, public reply, allow role mentions |

## 4. Targets, templates, utilities

| Old UI | Request | API → storage | Discord result | Prototype |
| --- | --- | --- | --- | --- |
| "Send to channel or thread" picker (`data-channels-threads`, types 0/5/10/11/12; "Use this ID" fallback) | `channel_id` form field | validated per send: guild ownership, channel type, archived/locked thread handling (`_resolve_destination`, `_prepare_thread_destination`) | message created in that channel; archived threads reopened and auto-archive extended to 7 days when accepted | **Send-to select** (mock data, disabled send) |
| Send button `#eb-send-btn` + confirm dialog | POST `/embedbuilder/send` | nonce replay protection, upload cleanup, rollback of DB rows and message on failure | create message → PATCH component `custom_id`s → persist panels/bindings | **Not implemented by design** — the prototype never sends |
| "Save Template" + name `#eb-template-name` | POST `/embedbuilder/template/save` (line 1151) | `embed_templates.data` = `{content, embeds, buttons, select_menus, panel_config[, action_select_menus, action_sets]}`; **attachments are not stored** | none | **Not implemented** (drafts only) |
| Load / Delete template (`#eb-template-select`, Load, Delete) | GET `/embedbuilder/templates`, GET/DELETE `/embedbuilder/template/<name>` | same table | none | replaced by **fixtures** in the prototype |
| JSON Bridge (import studio JSON, export studio JSON, export Discord payload) + "Copy JSON" | client-side only | — | — | **Serialized payload inspector + Copy JSON** replaces the export half; import is not in the prototype |
| Undo / Redo `#eb-undo-btn`, `#eb-redo-btn` | client history stack | — | — | **Not in the prototype** (planned: `embed/store.js` history) |
| Live preview `#eb-preview`, mobile badge `#eb-mobile-preview-badge` | client-side DOM | — | — | **Preview rendered from the serialized payload**, labelled approximate |
| Counters: content 0/2000, embeds 1/10, components 0/5 rows, action-menu 0/5 rows, attachments 0/10 | client + server checks | — | Discord's own rejection as the final word | **Budget chips** (content/embeds/rows, or components/text in V2) + error list |
| Mention modal `#eb-mention-modal`, emoji picker `#eb-emoji-popover`, app-emoji import (`/app-emojis`, line 1393) | client; `/app-emojis` for imports | app emoji table | emoji in content/labels | **Gap**: plain emoji text fields only |
| Colour swatches under each embed | client | — | — | **Gap**: native colour input + hex field |
| Mobile tabs `#eb-mobile-tabs` | client | — | — | **Edit / Preview tabs** that keep scroll, open block and draft |

## 5. Where the old page stops

- It builds `content`/`embeds` and **legacy** Action Rows only. There is no
  Components V2 format anywhere in the send route: `discord_payload` gets
  `content`, `embeds`, `components` (Action Rows), `nonce`, `attachments`.
- Attachments are bytes in flight, never stored, so a draft cannot restore them.
- Templates cannot carry attachments, by design.
- The page is phone-hostile in a measurable way — see
  `04-known-traps.md`, trap 8.

## 6. Parity summary

Everything the old editor can send is either **implemented in the prototype**
(content, embeds, attachments, role buttons + panel modes, role selects, action
menus + Action Sets, target selection, limits, preview, JSON export) or
**explicitly out of scope** for this stage (sending, template CRUD, JSON import,
undo/redo, emoji/mention pickers, app-emoji import). The production integration
plan must add the out-of-scope rows back before the old page can be retired.
