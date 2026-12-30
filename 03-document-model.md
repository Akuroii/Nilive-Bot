# Stage A — the document model (one page)

## The rule

**Classic and Components V2 are two formats of one document, not two
documents and not a new model.** There is exactly one envelope, one id
scheme, one asset registry and one draft record; `format` decides how
`toPayload()` serializes it.

```
// production envelope = today's model.js document + five new keys
MessageDocument
  schema: 1
  id: "doc_…"
  guildId: "1001"
  format: "classic" | "v2"        ← NEW: the only switch
  content: ""                     ← classic (unchanged, model.js)
  embeds: [Embed]                 ← classic (unchanged, model.js)
  components: [Node]              ← NEW: V2 tree
  attachments: [File]             ← NEW: message-level in both formats
  actionSets: [ActionSet]         ← NEW: guild-owned bot replies
  target: { channelId }           ← NEW
  assets: { assetId: {…} }        ← unchanged (shared: images, bytes)
```

This is an **extension of `dashboard/static/js/embed/model.js`**, which
already owns `content`, `embeds`, ids, assets and `toDiscordPayload()`
(`model.js:424`). No third model, no parallel normalization path, and no
second payload transform: `toDiscordPayload()` grows a `format` branch, it
does not get a sibling.

The **ordered block list is the editor's projection**, not a second document.
Inline list editing needs stable node identity and an order that spans
content, embeds, rows and containers, which a `content`/`embeds`/`components`
triple cannot express directly; the prototype therefore edits
`blocks: [Block]` and derives the payload from it:

```
blocks ──format: classic──▶ content + embeds + rows ──▶ payload
       └─format: v2──────▶ components tree        ──▶ payload
```

When porting, `store.js` keeps the block projection and the document keys stay
the source of truth for persistence and validation; the payload produced is
byte-identical to what the prototype shows. Draft records keep the same
envelope either way.

## Classic format

```jsonc
// editor document (normalized)
{ "schema": 1, "id": "doc_1", "guildId": "1001", "format": "classic",
  "content": "**Welcome**",
  "embeds": [ { "id": "e1", "title": "Rules", "color": 8129727,
                "fields": [ { "id": "f1", "name": "Staff", "value": "…", "inline": true } ],
                "image": { "kind": "url", "url": "https://…" } } ],
  "blocks": [ { "type": "role_buttons", "buttons": [ { "roleId": "2002",
                "requiredRoleId": "2001", "boosterOnly": false, "expiryDays": 30 } ] } ] }

// serialized payload (what a send route posts)
{ "content": "**Welcome**",
  "embeds": [ { "title": "Rules", "color": 8129727, "fields": [ … ] } ],
  "components": [ { "type": 1, "components": [
      { "type": 2, "style": 3, "label": "Gamer",
        "custom_id": "rr_2002_draft" } ] } ] }
```

`custom_id`s are **draft** ids on purpose. The send route rewrites them with
the real message id, and that rewrite is where the Action-Row assumption bites
(`04-known-traps.md`, trap 2).

## Components V2 format

```jsonc
{ "flags": 32768,                    // IS_COMPONENTS_V2
  "components": [
    { "type": 17, "accent_color": 5793266, "components": [   // Container
        { "type": 10, "content": "## Welcome" },             // TextDisplay
        { "type": 9, "components": [ { "type": 10, "content": "Step 1…" } ],
          "accessory": { "type": 2, "style": 2, "label": "Read rules",
                         "custom_id": "section_draft_s1" } },   // Section
        { "type": 14, "divider": true, "spacing": 1 },        // Separator
        { "type": 12, "items": [ { "media": { "url": "https://…" } } ] },
        { "type": 1, "components": [ { "type": 3, "custom_id": "rr_sel_draft_0",
            "placeholder": "Pick a role", "min_values": 1, "max_values": 1,
            "options": [ { "label": "Gamer", "value": "2002" } ] } ] } ] },
    { "type": 18, "label": "More details", "collapsed": false,   // see note
      "components": [ { "type": 10, "content": "…" } ] } ] }
```

Notes and limits enforced by the prototype:

| Rule | Value | Where |
| --- | --- | --- |
| Total components (every node, accessories included) | 40 | `dashboard/static/js/embed/nero/editor-doc.js` `v2Budget()` |
| Text across `TextDisplay`s | 4000 characters | same |
| Top-level components | 10 | same |
| Nesting | Container/section/media/separator/rows/collapsible at top level; Container may not nest; Section holds only TextDisplay (≤3) + one accessory; Action Row holds buttons/selects only | `validate()` |
| `content` / `embeds` present in a V2 message | invalid — V2 replaces them | `validate()` |

**Collapsible is a modelled assumption.** The brief requires it and
`discord.py 2.7.1` has no class for it, but no public component table was
consulted in this task (external research was out of scope). The prototype
serializes `{ "type": 18, "label", "collapsed", "components" }` and isolates
the constant in `doc.js` (`T.COLLAPSIBLE`), so the number and field names can
be corrected in one place before any send. Treat it as unverified.

## Conversion is a new draft, never in place

`classicToV2(doc)` returns `{ doc, losses[], budget }`:

- content → leading `TextDisplay`;
- each embed → its own `Container` (accent = embed colour) with a `Section`
  (author line, title, description, fields as text) and a `MediaGallery` for
  the image; thumbnail becomes the section accessory;
- role buttons / selects / action menus / attachments → carried over;
- **losses are computed and listed**, not swallowed: author icon, footer icon,
  inline field layout, empty embeds dropped, and any trim needed to reach the
  4000-character text budget;
- the source document is untouched; the caller gets a new document id.

The prototype writes the result into the guild's **V2 draft slot** and leaves
the Classic draft exactly as it was (acceptance test asserts payload equality
after switching back).

## Drafts and assets

One record per `(guildId, format)`, envelope mirrored from `drafts.js`
(`{ key, guildId, format, docId, updatedAt, doc }`) with bytes in a separate
`assets` store keyed by `assetId`. Production uses `drafts.js` +
`asset-store.js` unchanged; the prototype's `draft.js` exists so the prototype
can run with no dashboard server.

## Why V2 must not go through discord.py

`LayoutView.from_message()` round-trips a message into discord.py objects and
back; with 2.7.1 that drops Collapsible and Overflow and raises on an Overflow
section accessory (verified: neither class exists). The V2 send path must post
raw REST JSON to `POST /channels/{id}/messages` and PATCH the same JSON, never
a `View`. Classic role panels keep using discord.py Views (they are Action
Rows only) — that is the one place Views are still correct.
