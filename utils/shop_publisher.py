"""
Shop Publisher — the fixed token resolver and design-draft preview assembly.

This module owns the middle of the Template/Design -> Discord message pipeline
and is the ONE place a token is ever interpreted. The publish path must call
the same functions, so "preview == publish" is an identity, not a promise.

THE TOKEN RESOLVER IS FIXED, DETERMINISTIC AND NON-PROGRAMMABLE (locked):

  * A FIXED catalog (TOKEN_CATALOG below). Every resolvable name exists there,
    with a label, a group and a description; nothing outside it ever resolves.
    The user-facing short spellings ({{name}}, {{price}}, ...) are a FIXED
    alias table (TOKEN_ALIASES) over the collision-safe canonical namespace
    ({{product.name}} ...) — still just lookups, never a language.
  * DETERMINISTIC: pure functions, no clock, no randomness, no IO. Unicode
    Emoji validation uses the pinned `emoji` package's fixed sequence table;
    all other resolution is standard-library code plus the read-only
    validators/labels it reuses. The same inputs always produce byte-identical
    output.
  * NON-PROGRAMMABLE: the syntax is a bare lookup `{{product.name}}` /
    `{{name}}` (optional inner whitespace). There are no expressions, no
    nesting, no conditions, no filters, no pipes, no arithmetic, no function
    calls, no loops. A resolved VALUE is never re-scanned for tokens, so
    product text containing `{{...}}` can never inject or escalate a lookup.
    Anything that is not exactly a catalog token (or alias) is left verbatim
    in the output and reported as an unknown-token warning.

THE DESIGN DRAFT (Step 0 contract) is what preview_design() consumes:

    {
      "id":            int | 0,            # optional, seeds select custom_ids
      "presentation":  {"mode", "content", "embeds"},
      "products":      [root_product_id, ...],   # THE ROSTER — ROOTS ONLY
      "action":        {"kind", "entries", "require_confirmation"?, ...},
                             # see build_purchase_action; absent flag = false
    }

Locked roster / purchase-option invariants (option_of_id on shop_items rows;
the field is synthetic until the column lands — validators read it via .get()
so a missing column simply means "every row is a root"):

  * products[] is the Design's explicit ROOT-PRODUCT roster: only rows with
    option_of_id IS NULL may appear. A purchase-option row in products[] is
    rejected (option_in_roster) — options are never independent products.
  * An action entry may reference a purchase-option row only when that row's
    ROOT product is present in products[] (option_outside_roster otherwise).
  * product_select entries are ROOT-PRODUCT ONLY; the entry purchases that
    exact row (the product's default purchasable form).
  * option_select entries resolve to exactly ONE product family:
    root(e1) == root(e2) == ... — the root itself and/or its DIRECT option
    rows; option-of-option chains are rejected.
  * buttons entries may reference a root product or a purchase-option row.
  * There is no is_purchasable flag: a row is reachable through the shop only
    when a published Design action references it.

PURCHASE ACTIONS resolve to the EXISTING purchase mechanism — never a second
engine. Every entry's custom_id is `shop_buy_<row_id>` — the family
cogs/shop.py's on_interaction already dispatches to process_purchase(). A
legacy single Select carries `shop_buy_sel_<context_id>`; each configurable
menu carries a unique `shop_buy_sel_<context_id>_<menu_index>`. Both keep
`shop_buy_<row_id>` in each option value, and cogs/shop.py routes either
component ID into the SAME process_purchase() mechanism.

FREE rendering is presentation-only (locked): a free row (zero price, no
diamond price — e.g. Prestige VI) renders its price slot as FREE_LABEL
(exact `𝐅𝐫𝐞𝐞` glyphs) and an empty button label defaults to exactly FREE_LABEL.
No purchase-flow or paid-product-validation change happens here — that is a
later isolated step. Paid-product validation (utils/shop_validation.py) is
untouched by this module.

Template shape: embed_templates rows as loaded by the Embed Builder API — a
whole message {"content": str, "embeds": [...]}. Legacy rows that predate that
shape (a bare embed dict) normalize through normalize_template_doc(), the same
rule dashboard/api/embedbuilder.py applies on read, so both readers agree.

Pure Python: no Flask, no Discord, no database access — the dashboard route and
scripts/test_shop_publisher.py both exercise this module directly.
"""

import re
from copy import deepcopy

import emoji as unicode_emoji

from utils.embed_schema import validate_message
from utils.discord_limits import (
    BUTTON_LABEL_MAX,
    COMPONENT_ROWS_MAX,
    CUSTOM_ID_MAX,
    MESSAGE_EMBEDS_MAX,
    SELECT_OPTION_DESCRIPTION_MAX,
    SELECT_OPTION_LABEL_MAX,
    SELECT_OPTIONS_MIN,
    SELECT_OPTIONS_MAX,
    SELECT_PLACEHOLDER_MAX,
)

# A String Select consumes one Action Row; the shared Discord limits table is
# the sole source for its option-count and Action Row caps.

# The exact Free glyphs (mathematical bold): U+1D405 U+1D42B U+1D41E U+1D41E
# (𝐅𝐫𝐞𝐞). ONE constant — the purchase-action label rule and the
# price_display token are the only writers of this string.
FREE_LABEL = "\U0001D405\U0001D42B\U0001D41E\U0001D41E"

# ── The fixed token catalog (insertion order = display order) ───────────────
# One entry per resolvable canonical name. The UI's "Insert Dynamic Field"
# menu renders exactly this (label + group), so an admin and the resolver can
# never disagree about what is available.
TOKEN_CATALOG = {
    "product.id": {
        "label": "ID", "group": "Product",
        "description": "The product's shop id (shop_items.id).",
    },
    "product.name": {
        "label": "Name", "group": "Product",
        "description": "The product name.",
    },
    "product.description": {
        "label": "Description", "group": "Product",
        "description": "The product description (empty when unset).",
    },
    "product.type": {
        "label": "Type", "group": "Product",
        "description": ("The stored item type (role, temp_role, xp_boost, "
                        "prestige, potion, title, custom)."),
    },
    "product.rarity": {
        "label": "Rarity", "group": "Product",
        "description": ("The item rarity (common, rare, epic, legendary, "
                        "mythical, secret)."),
    },
    "product.tier": {
        "label": "Prestige tier", "group": "Product",
        "description": ("The Prestige tier in roman numerals (I–VI), empty "
                        "for other items. Same value as {{product.prestige_tier}}."),
    },
    "product.prestige_tier": {
        "label": "Prestige tier", "group": "Product",
        "description": "The Prestige tier in roman numerals (I–VI), empty for other items.",
    },
    "product.duration": {
        "label": "Duration", "group": "Product",
        "description": "Duration in hours as text (e.g. \"72h\"), empty when permanent.",
    },
    "product.stock": {
        "label": "Stock", "group": "Product",
        "description": "Stock as text (e.g. \"12/20\"), empty when unlimited.",
    },
    "product.required_level": {
        "label": "Required level", "group": "Product",
        "description": "Required level as text, empty when there is no requirement.",
    },
    "product.image": {
        "label": "Image", "group": "Product",
        "description": ("The item icon URL, empty when unset. Same value as "
                        "{{product.icon_url}}."),
    },
    "product.icon_url": {
        "label": "Image URL", "group": "Product",
        "description": "The item icon URL, empty when unset.",
    },
    "product.emoji": {
        "label": "Prepared image emoji", "group": "Product",
        "description": ("The explicitly prepared application emoji for the item icon, empty until prepared. "
                        "Supported only in message content, embed descriptions, and embed field values."),
    },
    "product.price": {
        "label": "Price (amount)", "group": "Price",
        "description": ("The price amount in grouped digits (e.g. \"1,500\"), "
                        "\"0\" when free. Combine with {{product.currency}}."),
    },
    "product.price_display": {
        "label": "Price (full)", "group": "Price",
        "description": ("The all-in-one price line \"1,500 🪙 Coins\" — or "
                        "exactly 𝐅𝐫𝐞𝐞 for a free product."),
    },
    "product.price_amount": {
        "label": "Price (raw)", "group": "Price",
        "description": "The raw price number as plain digits.",
    },
    "product.currency": {
        "label": "Currency", "group": "Price",
        "description": ("Display name of the currency this product charges in "
                        "(e.g. \"Coins\"). Same value as {{product.currency_name}}."),
    },
    "product.currency_name": {
        "label": "Currency name", "group": "Price",
        "description": "Display name of the currency this product charges in.",
    },
    "product.currency_emoji": {
        "label": "Currency icon", "group": "Price",
        "description": "Icon of the currency this product charges in.",
    },
}

# The user-facing short spellings (locked V1 field list) are FIXED aliases of
# the canonical namespace — a lookup table, never a template language. The
# Insert Dynamic Field menu always inserts the canonical spelling.
TOKEN_ALIASES = {
    "name": "product.name",
    "description": "product.description",
    "duration": "product.duration",
    "stock": "product.stock",
    "price": "product.price",
    "currency": "product.currency",
    "image": "product.image",
    "type": "product.type",
    "rarity": "product.rarity",
    "tier": "product.tier",
}

# {{ name }} / {{product.name }} with optional inner whitespace. Deliberately
# NOT a template language: the pattern cannot express anything but a dotted
# identifier.
TOKEN_RE_PATTERN = r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}"
TOKEN_RE = re.compile(TOKEN_RE_PATTERN)

# V1 picker grouping reuses the existing `type` column only — the display
# order of the groups, matching the Shop admin form's type order. This is a
# transitional grouping until the Category model lands (Step 1); nothing here
# invents a category system.
TYPE_GROUP_ORDER = ("role", "temp_role", "xp_boost", "prestige", "potion",
                    "title", "custom")

# The two fixed presentation modes (server policy — NOT a template language):
#   per_product — the presentation's EMBEDS fan out once per roster product
#                 (product tokens resolve against that product). Message
#                 content resolves against the product only when the roster
#                 has exactly one product; otherwise product tokens in the
#                 content stay verbatim and are reported.
#   frame       — the presentation resolves ONCE as the shop frame; product
#                 tokens anywhere in it stay verbatim and are reported.
#                 The roster products are presented by the purchase action.
PRESENTATION_MODES = ("per_product", "frame")

ACTION_KINDS = ("buttons", "product_select", "option_select")


def type_group_key(item_type: str):
    """Sort key placing the known `type` groups first, in shop-form order."""
    try:
        return (0, TYPE_GROUP_ORDER.index(item_type), item_type)
    except ValueError:
        return (1, 0, item_type or "")


def canonical_token(key: str) -> str:
    """The catalog key a typed name resolves through (aliases included)."""
    if key in TOKEN_CATALOG:
        return key
    return TOKEN_ALIASES.get(key, "")


def token_catalog_payload() -> list:
    """The fixed catalog in display order, for the Insert Dynamic Field menu."""
    aliases_by_key = {}
    for alias, target in TOKEN_ALIASES.items():
        aliases_by_key.setdefault(target, []).append(alias)
    return [
        {
            "token": "{{" + key + "}}",
            "key": key,
            "label": entry["label"],
            "group": entry["group"],
            "description": entry["description"],
            "aliases": ["{{" + a + "}}" for a in aliases_by_key.get(key, [])],
        }
        for key, entry in TOKEN_CATALOG.items()
    ]


def normalize_template_doc(doc) -> dict:
    """embed_templates.data -> {"content": str, "embeds": [dict, ...]}.

    The same normalization dashboard/api/embedbuilder.py applies on read:
    legacy rows (a bare embed dict, no "content"/"embeds" keys) become a
    one-embed message; missing content becomes ""; non-dict embeds drop out.
    """
    if not isinstance(doc, dict):
        return {"content": "", "embeds": []}
    if "embeds" not in doc and "content" not in doc:
        return {"content": "", "embeds": [deepcopy(doc)]}
    content = doc.get("content")
    embeds = doc.get("embeds")
    return {
        "content": content if isinstance(content, str) else "",
        "embeds": [deepcopy(e) for e in (embeds or []) if isinstance(e, dict)],
    }


def charging_amount(product: dict):
    """(column_key, amount) — the same rule cogs/shop.py charges with:
    a diamond price takes precedence; otherwise the coin price applies."""
    price_diamonds = (product or {}).get("price_diamonds")
    if price_diamonds:
        return "diamonds", int(price_diamonds)
    return "balance", int((product or {}).get("price") or 0)


def is_free(product: dict) -> bool:
    """A free product: zero charge (no coin price, no diamond price)."""
    _column_key, amount = charging_amount(product)
    return amount == 0


def format_price(amount: int, currency_name: str, currency_emoji: str) -> str:
    """Mechanical price rendering — thousands separators + icon + name.

    Never special-cases zero: the FREE_LABEL presentation happens in
    display_price() and the purchase-action label rules, deliberately in
    exactly two places.
    """
    return f"{int(amount):,} {currency_emoji} {currency_name}"


def display_price(amount: int, currency_name: str, currency_emoji: str,
                  free: bool) -> str:
    """The all-in-one price line: exactly FREE_LABEL when free, else the
    mechanical format_price() form."""
    if free:
        return FREE_LABEL
    return format_price(amount, currency_name, currency_emoji)


def product_token_values(product: dict, currency: dict) -> dict:
    """Every catalog token -> the exact string it resolves to.

    `product` is one shop_items row as a dict; `currency` is the
    utils/currency.get_currency_config() shape. Absent fields resolve to empty
    strings rather than the literal text "None", so a template token over an
    unset column renders clean and is reported as an empty-value warning.
    """
    product = product or {}
    currency = currency or {}
    column_key, amount = charging_amount(product)
    bucket = currency.get("diamonds" if column_key == "diamonds" else "coins") or {}
    currency_name = bucket.get("name") or ("Diamonds" if column_key == "diamonds" else "Coins")
    currency_emoji = bucket.get("emoji") or ("💎" if column_key == "diamonds" else "🪙")
    free = is_free(product)

    duration_hours = product.get("duration_hours")
    max_stock = product.get("max_stock")
    current_stock = product.get("current_stock")
    required_level = product.get("required_level")
    prestige_tier = product.get("prestige_tier")

    if prestige_tier:
        # Read-only reuse of the single Prestige label source; no Prestige
        # behavior is implemented or modified here.
        from utils.prestige import tier_label
        tier_text = tier_label(int(prestige_tier))
    else:
        tier_text = ""

    return {
        "product.id": str(int(product.get("id") or 0)),
        "product.name": str(product.get("name") or ""),
        "product.description": str(product.get("description") or ""),
        "product.type": str(product.get("type") or ""),
        "product.rarity": str(product.get("rarity") or "common"),
        "product.tier": tier_text,
        "product.prestige_tier": tier_text,
        "product.duration": f"{int(duration_hours)}h" if duration_hours else "",
        "product.stock": (
            f"{int(current_stock or 0)}/{int(max_stock)}" if max_stock else ""),
        "product.required_level": (
            str(int(required_level)) if required_level else ""),
        "product.image": str(product.get("icon_url") or ""),
        "product.icon_url": str(product.get("icon_url") or ""),
        "product.emoji": str(product.get("app_emoji") or ""),
        "product.price": f"{int(amount):,}",
        "product.price_display": display_price(
            amount, currency_name, currency_emoji, free),
        "product.price_amount": str(amount),
        "product.currency": currency_name,
        "product.currency_name": currency_name,
        "product.currency_emoji": currency_emoji,
    }


# The documented text surfaces a token may appear in. Resolution is confined to
# these paths (mirroring utils/embed_schema.py's error paths) so the walk can
# never wander into an unknown key and quietly start interpreting editor data.

def _embed_text_leaves(embed: dict, prefix: str, visit) -> None:
    """Visit EVERY string leaf of one embed exactly once.

    Single-visit is a correctness requirement, not an optimisation: both
    callers act per visit. resolve_message() substitutes tokens into the leaf
    it is handed, so visiting a leaf twice would resolve its own output a second
    time (and record the token twice); flag_plain_surface_custom_emoji() would
    report the same surface twice. Each leaf therefore appears in exactly one
    traversal below — the grouped pass owns image.url / thumbnail.url, and the
    separate image/thumbnail loop that used to repeat them is gone.
    """
    for key in ("title", "description", "url", "timestamp"):
        if isinstance(embed.get(key), str):
            visit(embed, key, f"{prefix}.{key}")
    for group, keys in (("author", ("name", "url", "icon_url")),
                        ("footer", ("text", "icon_url")),
                        ("provider", ("name",)),
                        ("image", ("url",)),
                        ("thumbnail", ("url",))):
        node = embed.get(group)
        if isinstance(node, dict):
            for key in keys:
                if isinstance(node.get(key), str):
                    visit(node, key, f"{prefix}.{group}.{key}")
    fields = embed.get("fields")
    if isinstance(fields, list):
        for i, field in enumerate(fields):
            if not isinstance(field, dict):
                continue
            for key in ("name", "value"):
                if isinstance(field.get(key), str):
                    visit(field, key, f"{prefix}.fields.{i}.{key}")


def _product_emoji_surface_supported(path: str) -> bool:
    """Only content, embed descriptions, and embed field values may render it."""
    parts = path.split(".")
    return (
        path == "content"
        or (len(parts) == 3 and parts[0] == "embeds" and parts[1].isdigit()
            and parts[2] == "description")
        or (len(parts) == 5 and parts[0] == "embeds" and parts[1].isdigit()
            and parts[2] == "fields" and parts[3].isdigit() and parts[4] == "value")
    )


# Discord renders custom-emoji markup (`<:name:id>`) in MESSAGE CONTENT, embed
# DESCRIPTIONS and embed FIELD VALUES. It does not render it in an embed TITLE,
# AUTHOR name, or FOOTER text — those surfaces show the markup literally. This
# is a documented Discord restriction, not a library limitation, so the only
# honest behaviour is to warn instead of publishing text the author reasonably
# expects to become an image.
_CUSTOM_EMOJI_MARKUP_RE = re.compile(r"<a?:[A-Za-z0-9_]{2,32}:[0-9]+>")
_CUSTOM_EMOJI_PLAIN_SURFACES = {
    "title": "an embed title",
    "author.name": "an embed author name",
    "footer.text": "an embed footer",
    "provider.name": "an embed provider name",
    # URLs never render an emoji; markup there is a paste mistake, and it would
    # silently produce a broken link.
    "author.url": "an embed author URL",
    "author.icon_url": "an embed author icon URL",
    "footer.icon_url": "an embed footer icon URL",
    "image.url": "an embed image URL",
    "thumbnail.url": "an embed thumbnail URL",
}


def _plain_surface_from_path(path: str):
    """Map an embed leaf path to the custom-emoji-unfriendly surface it is on.

    Returns (surface_key, human_name), or (None, None) when the surface CAN
    render custom emoji (message content, an embed description, a field value).
    Paths look like ``embeds.0.title``, ``embeds.0.author.name``,
    ``embeds.0.footer.text`` or ``embeds.0.fields.2.name``, so the decision is
    made on the segments AFTER ``embeds.<index>``.
    """
    parts = path.split(".")
    if len(parts) < 3 or parts[0] != "embeds" or not parts[1].isdigit():
        return None, None
    tail = ".".join(parts[2:])
    if tail in _CUSTOM_EMOJI_PLAIN_SURFACES:
        return tail, _CUSTOM_EMOJI_PLAIN_SURFACES[tail]
    if tail.startswith("fields.") and tail.endswith(".name"):
        return "fields.name", "an embed field name"
    return None, None


def flag_plain_surface_custom_emoji(embeds, warning_sink: list) -> None:
    """Report custom-emoji markup on surfaces Discord renders literally.

    Purely additive reporting: the text is left exactly as authored (it is the
    user's content), but the design can no longer claim it is publish-clean, so
    the publish gate can ask for an explicit acknowledgement or refuse.
    """
    if not isinstance(embeds, list):
        return
    for index, embed in enumerate(embeds):
        if not isinstance(embed, dict):
            continue

        def visit(node, key, path):
            value = node.get(key)
            if not isinstance(value, str):
                return
            if "<:" not in value and "<a:" not in value:
                return
            surface_key, human = _plain_surface_from_path(path)
            if surface_key is None:
                return
            for match in _CUSTOM_EMOJI_MARKUP_RE.finditer(value):
                warning_sink.append({
                    "code": "custom_emoji_not_rendered",
                    "path": path,
                    "message": (
                        f"{match.group(0)} at {path} will be shown as literal text: "
                        f"Discord does not render custom emoji in {human}. Use message "
                        "content, an embed description or a field value instead, or "
                        "remove the markup."),
                })

        _embed_text_leaves(embed, f"embeds.{index}", visit)


def resolve_string(text: str, path: str, values: dict, used: list) -> str:
    """Substitute catalog tokens through ONE documented text surface.

    Unknown and ordinary context-less tokens remain verbatim. product.emoji is
    deliberately narrower: unsupported surfaces remain verbatim and block
    publication, while supported no-context uses become empty with a warning
    rather than publishing a broken literal token.
    """
    if not isinstance(text, str) or "{{" not in text:
        return text

    def repl(match):
        key = match.group(1)
        canonical = canonical_token(key)
        has_value = canonical in values if canonical else False
        unsupported = canonical == "product.emoji" and not _product_emoji_surface_supported(path)
        resolved = has_value and not unsupported
        value = values.get(canonical, "") if has_value else ""
        empty_without_context = canonical == "product.emoji" and not has_value and not unsupported
        used.append({
            "token": match.group(0),
            "key": key,
            "canonical": canonical,
            "path": path,
            "resolved": resolved,
            "known": bool(canonical),
            "value": value if resolved else "",
            "unsupported_surface": unsupported,
            "empty_without_context": empty_without_context,
        })
        if unsupported:
            return match.group(0)
        if empty_without_context:
            return ""
        # Known values are emitted once and never re-scanned.
        return value if resolved else match.group(0)

    return TOKEN_RE.sub(repl, text)


def resolve_message(template_doc, values: dict):
    """Substitute catalog tokens through the template's text surfaces.

    Returns (resolved_doc, used):
      resolved_doc — a NEW normalized message dict; the input is never mutated.
      used — one entry per token occurrence, in document order.
    """
    doc = normalize_template_doc(template_doc)
    used = []

    if isinstance(doc["content"], str):
        doc["content"] = resolve_string(doc["content"], "content", values, used)
    for i, embed in enumerate(doc["embeds"]):
        _embed_text_leaves(
            embed, f"embeds.{i}",
            lambda node, key, path: node.__setitem__(
                key, resolve_string(node[key], path, values, used)))
    return doc, used


# ── Purchase actions (config-driven; one existing engine) ───────────────────

DEFAULT_ENTRY_LABELS = {
    "buttons": "Buy {{product.name}}",
    "product_select": "{{product.name}}",
    "option_select": "{{product.name}} — {{product.price}} {{product.currency}}",
}

DEFAULT_PLACEHOLDERS = {
    "product_select": "Select…",
    "option_select": "Select…",
}

_CUSTOM_EMOJI_RE = re.compile(r"<(a?):([A-Za-z0-9_]{2,32}):([0-9]+)>")
_CUSTOM_EMOJI_CANDIDATE_RE = re.compile(r"<a?:[^<>]*(?:>|$)")


def _remove_custom_emoji_candidates(label: str, matches: list) -> str:
    """Remove attempted custom-emoji markup without disturbing other text."""
    cleaned = label
    for match in reversed(matches):
        before, after = cleaned[:match.start()], cleaned[match.end():]
        if before and after and before[-1].isspace() and after[0].isspace():
            before = before.rstrip() + " "
            after = after.lstrip()
        cleaned = before + after
    return cleaned.strip()


def _button_label_emoji(label: str) -> tuple[str, str, list]:
    """Extract one Discord custom-emoji token from a Button label.

    Button labels are plain text at Discord's API boundary. A `<:name:id>` or
    `<a:name:id>` embedded in one therefore has to become the component's
    separate `emoji` property. When more than one token is attempted, keep the
    first valid token and strip the extras; malformed markup is also stripped.
    Every discarded token is reported so invalid or duplicate input is never
    silently sent as literal text.
    """
    matches = list(_CUSTOM_EMOJI_CANDIDATE_RE.finditer(label))
    if not matches:
        return label, "", []

    parsed = [_CUSTOM_EMOJI_RE.fullmatch(match.group(0)) for match in matches]
    valid_index = next((index for index, match in enumerate(parsed) if match), None)
    if valid_index is not None:
        selected = matches[valid_index]
        discarded = [match for index, match in enumerate(matches) if index != valid_index]
        warnings = []
        if discarded:
            warnings.append({
                "token": " ".join(match.group(0) for match in discarded),
                "message": ("A Button can contain only one custom emoji. Extra or "
                            "invalid custom-emoji markup was removed; the first valid "
                            "token was kept."),
            })
        # The selected token is removed from the label too: its markup is
        # represented only by the Discord component emoji field.
        return (_remove_custom_emoji_candidates(label, matches),
                selected.group(0), warnings)

    return _remove_custom_emoji_candidates(label, matches), "", [{
        "token": " ".join(match.group(0) for match in matches),
        "message": ("This is not a valid Discord custom emoji token. It was "
                    "removed from the Button label instead of being sent as text."),
    }]


def _button_emoji_field(raw: str) -> tuple[str, str]:
    """Return a real Unicode Emoji or valid Discord custom token.

    Shared by Button and Select-option Emoji fields. `emoji.is_emoji` checks
    complete RGI sequences rather than individual code points, so variation
    selectors, modifiers, flags, keycaps and ZWJ families are accepted without
    allowing ordinary text through as a component emoji name.
    """
    raw = str(raw or "").strip()
    if not raw:
        return "", ""
    if raw.startswith("<") or raw.endswith(">"):
        if _CUSTOM_EMOJI_RE.fullmatch(raw):
            return raw, ""
        return "", raw
    if unicode_emoji.is_emoji(raw):
        return raw, ""
    return "", raw


# Optional inline pricing for Select options. When `price_in_label` is true the
# resolved price line is appended to the option LABEL ("Black — 200 🪙 Coins")
# so a member sees cost without opening the choice. The price itself always
# comes from product_token_values()/display_price() — the same authority the
# {{product.price_display}} token uses — so a label can never disagree with the
# price the purchase gate charges.
PRICE_LABEL_SEPARATOR = " — "


def _select_label_price(entry_label: str, values: dict, free: bool,
                        warning_sink: list, index: int,
                        label_was_defaulted: bool = False) -> tuple[str, bool]:
    """Append the authoritative price line to a Select option label.

    Returns (label, price_was_shown). The price is only ever APPENDED to the
    text the author wrote — nothing is truncated and no character is replaced,
    so a label that would break Discord's limit keeps the author's text and
    reports the problem instead.

    Two guards keep the price from appearing twice, because the default
    option_select label already renders "{{product.name}} — {{product.price}}
    {{product.currency}}":

    * label_was_defaulted — the author left the label blank, so the label above
      is that price-bearing default. Appending again produced "Red — 200 Coins
      — 200 🪙 Coins" (and "Blue — 0 Coins — 𝐅𝐫𝐞𝐞" for a free row).
    * the resolved label text already carries this row's price display — covers
      an author who typed the price token into their own label by hand.

    Neither case is an error, so neither warns: the choice simply already shows
    the price the toggle asks for, which is what the author asked to see.
    """
    price_text = values.get("product.price_display") or (FREE_LABEL if free else "")
    if not price_text:
        return entry_label, False
    if label_was_defaulted or price_text in entry_label:
        # The label already shows this price; report it as shown so the
        # descriptor keeps agreeing with the label the member will see.
        return entry_label, True
    candidate = f"{entry_label}{PRICE_LABEL_SEPARATOR}{price_text}" if entry_label \
        else price_text
    if len(candidate) > SELECT_OPTION_LABEL_MAX:
        warning_sink.append({
            "code": "price_label_overflow",
            "path": f"action.entries.{index}.label",
            "message": (f"Showing the price in the label would make it "
                        f"{len(candidate)} characters; Discord's limit is "
                        f"{SELECT_OPTION_LABEL_MAX}. The label was left unchanged — "
                        "shorten it, or turn off “Show price in label”."),
        })
        return entry_label, False
    return candidate, True


def _select_label_emoji(entry_label: str, entry_emoji: str,
                        warning_sink: list, index: int) -> tuple[str, str, str]:
    """Decide the (label, emoji) pair for ONE Select option.

    Discord String Select options carry `label`, `description` and `emoji` as
    separate properties: custom-emoji markup left inside `label` is rendered as
    literal text, never as an image. Buttons have the same problem and it is
    already solved by `_button_label_emoji()` — moving the token into the
    component `emoji` field — so Select options reuse that exact parser here
    instead of shipping literal markup to Discord.

    Precedence mirrors the Button rule: the dedicated Emoji field wins, then a
    token written in the label. Whichever loses is reported, never silently
    dropped.

    `entry_label` is the already token-resolved label; `entry_emoji` is the
    already-normalized Emoji field (a validated Unicode emoji, a validated
    custom token, or "").
    """
    field_emoji = str(entry_emoji or "")
    parsed_label, label_emoji, label_issues = _button_label_emoji(
        str(entry_label or ""))

    emoji = field_emoji
    label = parsed_label
    for issue in label_issues:
        warning_sink.append({
            "code": "invalid_select_emoji",
            "path": f"action.entries.{index}.label",
            "message": f"{issue['message']} ({issue['token']}).",
        })

    if label_emoji:
        if field_emoji:
            warning_sink.append({
                "code": "invalid_select_emoji",
                "path": f"action.entries.{index}.emoji",
                "message": ("The Select option label and Emoji field both specify "
                            "an emoji. The Emoji field was kept and the markup was "
                            "removed from the label."),
            })
            emoji = field_emoji
        else:
            emoji = label_emoji
    return label, emoji


def root_of(row: dict) -> int:
    """The root product id of a row: its parent when it is a purchase-option
    row (option_of_id set), else its own id. The field is synthetic until the
    column lands — a missing key simply means the row is a root."""
    row = row or {}
    parent = row.get("option_of_id")
    return int(parent) if parent else int(row.get("id") or 0)


def is_option_row(row: dict) -> bool:
    """True for purchase-option rows (option_of_id set)."""
    return bool((row or {}).get("option_of_id"))


def entry_custom_id(row: dict) -> str:
    """The custom-id family cogs/shop.py already dispatches — for buttons the
    button's custom_id, for select options the option VALUE."""
    return f"shop_buy_{int((row or {}).get('id') or 0)}"


def _detect_raw_product_emoji(text: str, path: str, used: list) -> None:
    """Report product.emoji in a raw pass-through without resolving other tokens."""
    if not isinstance(text, str) or "{{" not in text:
        return
    for match in TOKEN_RE.finditer(text):
        key = match.group(1)
        canonical = canonical_token(key)
        if canonical != "product.emoji":
            continue
        used.append({
            "token": match.group(0), "key": key, "canonical": canonical,
            "path": path, "resolved": False, "known": True, "value": "",
            "unsupported_surface": True, "empty_without_context": False,
        })


def build_purchase_action(action_cfg: dict, rows_by_id: dict, currency: dict,
                          context_id: int = 0, used: list = None,
                          action_warnings: list = None) -> dict:
    """Action config + rows -> THE purchase action Phase 2+ publishes.

    Every entry resolves to the EXISTING `shop_buy_<row_id>` mechanism. A
    legacy single Select keeps `shop_buy_sel_<context_id>`; a configurable
    menu layout uses one unique `shop_buy_sel_<context_id>_<menu_index>` per
    menu. Each menu accepts Discord's actual 1–25 option range, and the layout
    may use up to the platform's five Action Rows. Option values remain the
    same `shop_buy_<row_id>` purchase handles in every menu.

    Button labels may include one Discord custom emoji token. The token is
    moved into the separate component emoji field; the remaining label text
    (if any) is resolved against that entry's product. Malformed or repeated
    emoji markup is removed and reported as a preview warning, never passed
    to Discord as literal label text.

    Free rows (locked presentation rule): an empty BUTTON label becomes
    exactly FREE_LABEL; an empty select label/description gets FREE_LABEL in
    the price slot (description). Token labels that use
    {{product.price_display}} render the same glyphs.

    Pass `used` to collect label occurrences into the shared token report and
    `action_warnings` to collect recoverable Button or Select-option Emoji
    field warnings.
    """
    cfg = action_cfg or {}
    kind = cfg.get("kind") if cfg.get("kind") in ACTION_KINDS else "buttons"
    entries_out = []
    menu_cfgs = cfg.get("menus") if kind != "buttons" else None
    multi_menu = isinstance(menu_cfgs, list) and bool(menu_cfgs)
    grouped_entries = [[] for _ in menu_cfgs] if multi_menu else None
    warning_sink = action_warnings if isinstance(action_warnings, list) else []

    for i, entry in enumerate(cfg.get("entries") or []):
        entry = entry if isinstance(entry, dict) else {}
        product_id = entry.get("product_id")
        row = rows_by_id.get(int(product_id)) if isinstance(product_id, int) \
            and not isinstance(product_id, bool) else None
        if row is None:
            continue
        values = product_token_values(row, currency)
        free = is_free(row)

        raw_label = entry.get("label") or ""
        has_label = bool(raw_label)
        # Inline pricing is computed once below; buttons never show it.
        built_price_in_label = False
        # True when the author left the label blank and we substituted a
        # DEFAULT_ENTRY_LABELS template. Those templates already contain the
        # product's price token (option_select ships "name — price currency"),
        # so inline pricing must not append a second copy. Tracked here because
        # only this point knows the difference between an authored label and a
        # synthesized one.
        label_was_defaulted = False
        label_tpl = str(raw_label) if has_label else ""
        raw_emoji = str(entry.get("emoji") or "")
        raw_emoji, invalid_field_emoji = _button_emoji_field(raw_emoji)
        if invalid_field_emoji:
            warning_sink.append({
                "code": "invalid_button_emoji" if kind == "buttons" else "invalid_select_emoji",
                "path": f"action.entries.{i}.emoji",
                "message": (f"{invalid_field_emoji} is not a valid Unicode emoji or "
                            "Discord custom emoji token; the Emoji field was ignored."),
            })
        if kind == "buttons":
            if has_label:
                label_tpl, label_emoji, invalid_label_emojis = _button_label_emoji(label_tpl)
                if label_emoji:
                    if raw_emoji:
                        warning_sink.append({
                            "code": "invalid_button_emoji",
                            "path": f"action.entries.{i}.emoji",
                            "message": ("The Button label and Emoji field both specify an "
                                        "emoji. The custom emoji in the label was kept and "
                                        "the Emoji field value was removed."),
                        })
                    raw_emoji = label_emoji
                for issue in invalid_label_emojis:
                    warning_sink.append({
                        "code": "invalid_button_emoji",
                        "path": f"action.entries.{i}.label",
                        "message": f"{issue['message']} ({issue['token']}).",
                    })
            # A label consisting only of a valid custom emoji is a valid
            # emoji-only button; do not synthesize the normal Buy label.
            if not has_label or (not label_tpl and not raw_emoji):
                label_tpl = FREE_LABEL if free else DEFAULT_ENTRY_LABELS[kind]
                label_was_defaulted = True
        elif not label_tpl:
            label_tpl = DEFAULT_ENTRY_LABELS[kind]
            label_was_defaulted = True

        desc_tpl = entry.get("description") or ""
        if not desc_tpl and free and kind != "buttons":
            desc_tpl = FREE_LABEL

        label = resolve_string(label_tpl, f"action.entries.{i}.label", values,
                               used if used is not None else [])
        description = resolve_string(
            desc_tpl, f"action.entries.{i}.description", values,
            used if used is not None else [])
        if kind != "buttons":
            # Select options carry the same `emoji` property a Button does, and
            # Discord renders custom-emoji markup left in `label` as literal
            # text. Move a token written in the label into the emoji property so
            # the two component types behave the same. Description stays
            # user-authored text: it has no emoji property of its own.
            label, raw_emoji = _select_label_emoji(
                label, raw_emoji, warning_sink, i)
            if not label and not raw_emoji:
                label = FREE_LABEL if free else DEFAULT_ENTRY_LABELS[kind]
            # Inline pricing is its own opt-in setting; when off, the label is
            # byte-identical to what it was before this feature existed.
            if entry.get("price_in_label") is True:
                label, built_price_in_label = _select_label_price(
                    label, values, free, warning_sink, i,
                    label_was_defaulted=label_was_defaulted)

        if used is not None:
            _detect_raw_product_emoji(
                str(entry.get("emoji") or ""), f"action.entries.{i}.emoji", used)

        built = {
            "product_id": int(row.get("id") or 0),
            "custom_id": entry_custom_id(row),
            "label": label,
            "description": description,
            "emoji": raw_emoji,
            "style": str(entry.get("style") or ("green" if kind == "buttons" else "")),
            "free": free,
        }
        if built_price_in_label:
            # Only present when the choice actually asked for inline pricing, so
            # the descriptor of an existing design stays byte-identical.
            built["price_in_label"] = True
        if multi_menu:
            raw_menu_index = entry.get("menu_index")
            menu_index = (raw_menu_index if type(raw_menu_index) is int
                          and 0 <= raw_menu_index < len(menu_cfgs) else 0)
            built["menu_index"] = menu_index
            grouped_entries[menu_index].append(built)
        entries_out.append(built)

    action = {"kind": kind, "entries": entries_out}
    if "require_confirmation" in cfg:
        action["require_confirmation"] = cfg.get("require_confirmation") is True
    if kind == "buttons":
        action["style"] = "green"   # /shop's existing button convention
    elif multi_menu:
        built_menus = []
        for menu_index, menu_cfg in enumerate(menu_cfgs):
            menu_cfg = menu_cfg if isinstance(menu_cfg, dict) else {}
            placeholder_tpl = menu_cfg.get("placeholder") or f"Select Menu {menu_index + 1}…"
            if not isinstance(placeholder_tpl, str):
                placeholder_tpl = f"Select Menu {menu_index + 1}…"
            placeholder = resolve_string(
                placeholder_tpl, f"action.menus.{menu_index}.placeholder", {},
                used if used is not None else [])
            built_menus.append({
                "component_custom_id": f"shop_buy_sel_{int(context_id or 0)}_{menu_index}",
                "placeholder": placeholder,
                "entries": grouped_entries[menu_index],
            })
        action["menus"] = built_menus
        # Keep the first-menu aliases for existing preview consumers. Publication
        # uses `menus` whenever it is present, so these aliases do not duplicate
        # a component or allow cross-menu interaction.
        action["component_custom_id"] = built_menus[0]["component_custom_id"]
        action["placeholder"] = built_menus[0]["placeholder"]
    else:
        action["component_custom_id"] = f"shop_buy_sel_{int(context_id or 0)}"
        placeholder_tpl = cfg.get("placeholder") or DEFAULT_PLACEHOLDERS[kind]
        action["placeholder"] = resolve_string(
            placeholder_tpl, "action.placeholder", {}, used if used is not None else [])
    return action

def validate_action_entries(action_cfg: dict, rows_by_id: dict,
                            roster_ids=None, deferred=None) -> list:
    """Structural + locked-invariant checks for one action config.

    Returns a list of {"code", "path", "message"} problems (empty = valid):
      unknown_action_kind, action_entry_count, action_menu_count,
      action_menu_entry_count, invalid_menu_index, invalid_product_ref,
      unknown_product, duplicate_entry, option_outside_roster,
      entry_not_in_roster, option_in_product_select, orphan_option,
      option_chain, option_select_multi_family, invalid_action_confirmation,
      invalid_menu_option_source, menu_option_source_not_root,
      menu_option_source_not_in_roster, menu_option_source_unknown,
      menu_option_source_mismatch (a Select Menu's recorded choice source).

    roster_ids (the Design's products[]) enforces the locked roster rule: an
    entry's ROOT product must be in the roster. Pass None to skip that rule.

    DRAFT SAVE contract (REVIEW/DRAFT_SAVE_DESIGN.md): when `deferred` is a
    list, COMPLETENESS problems (the minimum side of the entry/menu count
    checks — fixable by continuing to build) are collected there instead of
    blocking. Hard maxima and every integrity check always go to the returned
    list. Strict callers pass nothing and get the unchanged Step 0 contract.
    """
    problems = []
    def fail(code, path, message, completeness=False):
        bucket = deferred if (completeness and deferred is not None) else problems
        bucket.append({"code": code, "path": path, "message": message})
    cfg = action_cfg if isinstance(action_cfg, dict) else {}
    kind = cfg.get("kind")
    if kind not in ACTION_KINDS:
        return [{"code": "unknown_action_kind", "path": "action.kind",
                 "message": (f"Unknown purchase action kind {kind!r} — "
                             f"expected one of {', '.join(ACTION_KINDS)}.")}]

    if "require_confirmation" in cfg and not isinstance(cfg.get("require_confirmation"), bool):
        problems.append({
            "code": "invalid_action_confirmation",
            "path": "action.require_confirmation",
            "message": "action.require_confirmation must be a boolean.",
        })

    menus_present = "menus" in cfg
    menus = cfg.get("menus")
    # Select Menu choice sources, validated once the entries are known.
    pending_sources = []
    entries = cfg.get("entries")
    if not isinstance(entries, list):
        entries = []
        problems.append({"code": "action_entry_count", "path": "action.entries",
                         "message": "action.entries must be a list."})

    if kind == "buttons":
        if menus_present:
            problems.append({"code": "action_menus_not_allowed", "path": "action.menus",
                             "message": "Only a Select action can contain multiple menus."})
        count_message = "A button action needs 1–25 entries."
        if len(entries) > 25:
            problems.append({"code": "action_entry_count", "path": "action.entries",
                             "message": count_message})
        elif len(entries) < 1:
            fail("action_entry_count", "action.entries", count_message, completeness=True)
    elif not menus_present:
        if len(entries) > SELECT_OPTIONS_MAX:
            problems.append({"code": "action_entry_count", "path": "action.entries",
                             "message": (f"A Select action needs {SELECT_OPTIONS_MIN}–"
                                         f"{SELECT_OPTIONS_MAX} entries.")})
        elif len(entries) < SELECT_OPTIONS_MIN:
            fail("action_entry_count", "action.entries",
                 (f"A Select action needs {SELECT_OPTIONS_MIN}–"
                  f"{SELECT_OPTIONS_MAX} entries."), completeness=True)
        for i, entry in enumerate(entries):
            if isinstance(entry, dict) and "menu_index" in entry:
                problems.append({"code": "unexpected_menu_index",
                                 "path": f"action.entries.{i}.menu_index",
                                 "message": "menu_index is only valid when a Select Menu layout is configured."})
    else:
        if not isinstance(menus, list):
            problems.append({"code": "action_menu_count", "path": "action.menus",
                             "message": (f"action.menus must be a list containing 1–"
                                         f"{COMPONENT_ROWS_MAX} Select Menus.")})
            menus = []
        elif len(menus) > COMPONENT_ROWS_MAX:
            problems.append({"code": "action_menu_count", "path": "action.menus",
                             "message": (f"A Select action must contain 1–{COMPONENT_ROWS_MAX} "
                                         "menus; Discord allows at most one Select Menu per "
                                         "Action Row and five component rows per message.")})
        elif len(menus) < SELECT_OPTIONS_MIN:
            fail("action_menu_count", "action.menus",
                 (f"A Select action must contain 1–{COMPONENT_ROWS_MAX} "
                  "menus; Discord allows at most one Select Menu per "
                  "Action Row and five component rows per message."), completeness=True)

        menu_counts = [0] * len(menus)
        for i, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            menu_index = entry.get("menu_index")
            if isinstance(menu_index, bool) or not isinstance(menu_index, int) \
                    or menu_index < 0 or menu_index >= len(menu_counts):
                problems.append({"code": "invalid_menu_index",
                                 "path": f"action.entries.{i}.menu_index",
                                 "message": (f"Each entry must target a configured Select Menu "
                                             f"(index 0–{max(0, len(menu_counts) - 1)}).")})
            else:
                menu_counts[menu_index] += 1

        for menu_index, menu in enumerate(menus):
            path = f"action.menus.{menu_index}"
            if not isinstance(menu, dict):
                problems.append({"code": "invalid_action_menu", "path": path,
                                 "message": "Each Select Menu configuration must be an object."})
                continue
            placeholder = menu.get("placeholder", "")
            if not isinstance(placeholder, str):
                problems.append({"code": "invalid_action_menu_placeholder",
                                 "path": path + ".placeholder",
                                 "message": "A Select Menu placeholder must be text."})
            elif len(placeholder) > SELECT_PLACEHOLDER_MAX:
                problems.append({"code": "action_menu_placeholder_limit",
                                 "path": path + ".placeholder",
                                 "message": (f"A Select Menu placeholder must be at most "
                                             f"{SELECT_PLACEHOLDER_MAX} characters.")})
            # The choice SOURCE is validated after the entries are known (a
            # menu's family is proven by its entries), so collect it here.
            pending_sources.append((menu_index, path,
                                    ((placeholder[:60] + "…")
                                     if len(placeholder) > 60 else placeholder) or "unnamed",
                                    "option_of_id" in menu, menu.get("option_of_id")))
            count = menu_counts[menu_index]
            count_message = (f"Select Menu {menu_index + 1} must have "
                             f"{SELECT_OPTIONS_MIN}–{SELECT_OPTIONS_MAX} "
                             f"choices; it currently has {count}.")
            if count > SELECT_OPTIONS_MAX:
                problems.append({"code": "action_menu_entry_count", "path": path,
                                 "message": count_message})
            elif count < SELECT_OPTIONS_MIN:
                fail("action_menu_entry_count", path, count_message, completeness=True)

    seen = set()
    family_roots = []
    for i, entry in enumerate(entries):
        path = f"action.entries.{i}"
        entry = entry if isinstance(entry, dict) else {}
        product_id = entry.get("product_id")
        if isinstance(product_id, bool) or not isinstance(product_id, int):
            problems.append({"code": "invalid_product_ref",
                             "path": f"{path}.product_id",
                             "message": "entry product_id must be a product id (an integer)."})
            continue
        row = rows_by_id.get(product_id)
        if row is None:
            problems.append({"code": "unknown_product", "path": f"{path}.product_id",
                             "message": f"No product {product_id} in this guild."})
            continue
        if product_id in seen:
            problems.append({"code": "duplicate_entry", "path": f"{path}.product_id",
                             "message": f"Product {product_id} is already an entry of this action."})
        seen.add(product_id)

        root = root_of(row)
        family_roots.append(root)

        # Locked roster rule: the entry's ROOT must be in the Design roster.
        if roster_ids is not None and root not in roster_ids:
            if is_option_row(row):
                problems.append({
                    "code": "option_outside_roster", "path": path,
                    "message": (f"Purchase-option row {product_id} belongs to root "
                                f"product {root}, which is not in products[] — "
                                "add the root product to the roster first."),
                })
            else:
                problems.append({
                    "code": "entry_not_in_roster", "path": path,
                    "message": (f"Product {product_id} is not in the Design's "
                                "products[] roster."),
                })

        if kind == "option_select" and not is_option_row(row):
            problems.append({
                "code": "root_in_option_select", "path": path,
                "message": ("option_select entries must be direct options of the "
                            "selected root; the root itself cannot be an entry."),
            })

        if is_option_row(row):
            parent = rows_by_id.get(root)
            if parent is None:
                problems.append({"code": "orphan_option", "path": path,
                                 "message": (f"Purchase-option row {product_id} points "
                                             f"at root {root}, which does not exist.")})
            elif is_option_row(parent):
                problems.append({"code": "option_chain", "path": path,
                                 "message": ("Purchase options must sit directly under "
                                             "a root product — option-of-option chains "
                                             "are not allowed.")})
            if kind == "product_select":
                problems.append({
                    "code": "option_in_product_select", "path": path,
                    "message": ("product_select entries must be ROOT products "
                                "(option_of_id IS NULL) — purchase-option rows are "
                                "not independent products."),
                })

    if kind == "option_select" and family_roots:
        first = family_roots[0]
        distinct = []
        for root in family_roots:
            if root not in distinct:
                distinct.append(root)
        for i, root in enumerate(family_roots):
            if root != first:
                problems.append({
                    "code": "option_select_multi_family",
                    "path": f"action.entries.{i}",
                    "message": (f"Choices from different products cannot share one Select "
                                f"action: every choice must be an option of the SAME "
                                f"product. Entry {i} is an option of product {root}, while "
                                f"earlier choices belong to product {first}"
                                + (f" ({len(distinct)} products are mixed here)"
                                   if len(distinct) > 2 else "")
                                + ". Move it to its own Select action, or keep one "
                                  "product per Select Menu."),
                })

    # ── Select Menu choice sources (`option_of_id`) ────────────────────────
    # A menu's source is the ROOT product whose options it offers. It must be
    # a live root product, and — because a single Select action may only offer
    # one product family — it must be the family the menu's OWN entries resolve
    # to. Checking against the entries (not just products[]) means a stale or
    # hand-edited source is reported instead of silently changing which
    # products the menu offers. The supported multi-menu shape is therefore N
    # menus over ONE family, which is what the designer produces.
    entry_family = {}
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        product_id = entry.get("product_id")
        if isinstance(product_id, bool) or not isinstance(product_id, int):
            continue
        row = rows_by_id.get(product_id)
        if row is None:
            continue
        entry_family[i] = root_of(row)

    for menu_index, path, note, has_source, source in pending_sources:
        if not has_source:
            # A menu with no recorded source is REPAIRABLE, not lost: every
            # option_select choice in the action resolves to the same family
            # (enforced by option_select_multi_family above), so the source is
            # implied by the choices. Designs saved before this field was
            # persisted are exactly this case, and their published message is
            # unchanged because option_of_id never reaches Discord — it only
            # tells the Designer which product's options to list. So this is
            # not a publication blocker; the Designer re-derives it on restore
            # and writes it back on the next save.
            continue
        if isinstance(source, bool) or not isinstance(source, int):
            problems.append({
                "code": "invalid_menu_option_source", "path": path + ".option_of_id",
                "message": (f"Select Menu {menu_index + 1} (“{note}”) has an invalid option "
                            "source: option_of_id must be a product id (an integer)."),
            })
            continue
        source_row = rows_by_id.get(source)
        # A row that is not a ROOT product is categorically unfit as a source,
        # whatever products[] says — report that first so the message names the
        # real mistake instead of a roster symptom.
        if source_row is not None and is_option_row(source_row):
            problems.append({
                "code": "menu_option_source_not_root", "path": path + ".option_of_id",
                "message": (f"Select Menu {menu_index + 1} (“{note}”) offers the options of "
                            f"product {source}, which is itself an option of product "
                            f"{root_of(source_row)}. Only a root product can be an option "
                            "source."),
            })
            continue
        if roster_ids is not None and source not in roster_ids:
            problems.append({
                "code": "menu_option_source_not_in_roster", "path": path + ".option_of_id",
                "message": (f"Select Menu {menu_index + 1} (“{note}”) offers the options of "
                            f"product {source}, which is not in this design’s products[]. "
                            "Add that product to the design first."),
            })
            continue
        if source_row is None:
            problems.append({
                "code": "menu_option_source_unknown", "path": path + ".option_of_id",
                "message": (f"Select Menu {menu_index + 1} (“{note}”) offers the options of "
                            f"product {source}, which no longer exists in this server."),
            })
            continue
        mine = [family for index, family in entry_family.items()
                if isinstance(entries[index], dict)
                and entries[index].get("menu_index") == menu_index]
        mismatched = sorted({family for family in mine if family != source})
        if mismatched:
            problems.append({
                "code": "menu_option_source_mismatch", "path": path + ".option_of_id",
                "message": (f"Select Menu {menu_index + 1} (“{note}”) says it offers the "
                            f"options of product {source}, but its choices belong to "
                            f"product {mismatched[0]}. Point the menu at the product its "
                            "choices come from (a Select action may only offer one product "
                            "family)."),
            })
    return problems


def validate_design(design: dict, rows_by_id: dict, deferred=None) -> list:
    """The locked Design-draft contract (Step 0). Empty list = valid.

    products[] is the ROOT-PRODUCT roster: only rows with option_of_id IS NULL
    may appear; a purchase-option row there is rejected (option_in_roster).
    Action entries then follow validate_action_entries()' rules, including
    "an option row may appear in entries only when its root is in products[]".

    DRAFT SAVE contract (REVIEW/DRAFT_SAVE_DESIGN.md): when `deferred` is a
    list, COMPLETENESS problems (empty_roster + the minimum-side count checks)
    are collected there instead of blocking — the draft-save call site only.
    Preview and Publish pass nothing and keep the strict Step 0 gate.
    """
    problems = []
    design = design if isinstance(design, dict) else {}
    products = design.get("products")
    if not isinstance(products, list) or not products:
        if deferred is not None and isinstance(products, list):
            deferred.append({"code": "empty_roster", "path": "products",
                             "message": "products[] must list at least one root product."})
        else:
            problems.append({"code": "empty_roster", "path": "products",
                             "message": "products[] must list at least one root product."})
        products = []

    roster_ids = set()
    for i, pid in enumerate(products):
        path = f"products[{i}]"
        if isinstance(pid, bool) or not isinstance(pid, int):
            problems.append({"code": "invalid_product_ref", "path": path,
                             "message": "products[] entries must be product ids (integers)."})
            continue
        if pid in roster_ids:
            problems.append({"code": "duplicate_product", "path": path,
                             "message": "products[] must not contain duplicate root product ids."})
            continue
        row = rows_by_id.get(pid)
        if row is None:
            problems.append({"code": "unknown_product", "path": path,
                             "message": f"No product {pid} in this guild."})
            continue
        if is_option_row(row):
            problems.append({
                "code": "option_in_roster", "path": path,
                "message": (f"products[] is the ROOT-product roster — purchase-option "
                            f"row {pid} cannot appear as an independent product "
                            f"(it belongs to root {root_of(row)})."),
            })
            continue
        roster_ids.add(pid)

    problems.extend(validate_action_entries(
        design.get("action"), rows_by_id, roster_ids, deferred=deferred))
    return problems


# ── Preview warnings (deterministic, pathed) ────────────────────────────────

def _state_warnings(rows: list) -> list:
    """Per-product state warnings (disabled / out of stock), once per distinct
    product, in first-appearance order."""
    warnings = []
    seen = set()
    for row in rows:
        row = row or {}
        pid = int(row.get("id") or 0)
        if pid in seen:
            continue
        seen.add(pid)
        if not row.get("enabled", 1):
            warnings.append({
                "code": "product_disabled", "path": f"products[{pid}]",
                "message": (f"Product {row.get('name') or pid} is disabled — the "
                            "purchase action would refuse purchases."),
            })
        max_stock = row.get("max_stock")
        if max_stock and not row.get("current_stock"):
            warnings.append({
                "code": "product_out_of_stock", "path": f"products[{pid}]",
                "message": (f"Product {row.get('name') or pid} is out of stock "
                            f"(0/{int(max_stock)}) — the purchase action would "
                            "refuse purchases."),
            })
    return warnings


def _occurrence_warnings(used: list) -> list:
    warnings = []
    for entry in used:
        if entry.get("unsupported_surface"):
            warnings.append({
                "code": "unsupported_product_emoji_surface", "path": entry["path"],
                "message": (f"{entry['token']} at {entry['path']} is unsupported: use it only "
                            "in message content, embed descriptions, or embed field values. "
                            "It remains visible here and blocks publication until removed."),
            })
        elif not entry["resolved"]:
            if entry.get("known"):
                message = (f"Token {entry['token']} at {entry['path']} needs a product context. "
                           "Use it on a single-product card. It was left as typed.")
                if entry.get("empty_without_context"):
                    message = (f"Token {entry['token']} at {entry['path']} needs a single-product "
                               "context and was left empty rather than sent as a broken literal token.")
                warnings.append({"code": "unresolved_product_token", "path": entry["path"],
                                 "message": message})
            else:
                warnings.append({
                    "code": "unknown_token", "path": entry["path"],
                    "message": (f"Unknown token {entry['token']} at {entry['path']} "
                                "was left as typed — it is not in the token catalog."),
                })
        elif entry["value"] == "":
            message = (f"Token {entry['token']} at {entry['path']} resolved to an empty "
                       "value for this product.")
            if entry["canonical"] == "product.emoji":
                message = (f"Token {entry['token']} at {entry['path']} is empty because this "
                           "product icon is not prepared. Prepare it explicitly; preview and "
                           "publication never create emojis.")
            warnings.append({"code": "empty_value", "path": entry["path"], "message": message})
    return warnings


def _action_limit_warnings(action: dict) -> list:
    """Discord component limits (from the ONE limits table) on the BUILT
    action — publish blockers later, warnings now."""
    warnings = []
    kind = action.get("kind")
    label_max = BUTTON_LABEL_MAX if kind == "buttons" else SELECT_OPTION_LABEL_MAX
    for i, entry in enumerate(action.get("entries") or []):
        path = f"action.entries.{i}"
        if len(entry.get("label") or "") > label_max:
            warnings.append({"code": "action_limit", "path": f"{path}.label",
                             "message": (f"Entry label is {len(entry['label'])} "
                                         f"characters; Discord's limit is {label_max}.")})
        if len(entry.get("description") or "") > SELECT_OPTION_DESCRIPTION_MAX:
            warnings.append({
                "code": "action_limit", "path": f"{path}.description",
                "message": (f"Entry description is {len(entry['description'])} "
                            f"characters; Discord's limit is "
                            f"{SELECT_OPTION_DESCRIPTION_MAX}.")})
        if len(entry.get("custom_id") or "") > CUSTOM_ID_MAX:
            warnings.append({"code": "action_limit", "path": f"{path}.custom_id",
                             "message": "custom_id exceeds Discord's limit."})
    if kind != "buttons":
        menus = action.get("menus")
        if isinstance(menus, list) and menus:
            placeholders = [
                (f"action.menus.{index}.placeholder", (menu or {}).get("placeholder") or "")
                for index, menu in enumerate(menus) if isinstance(menu, dict)
            ]
        else:
            placeholders = [("action.placeholder", action.get("placeholder") or "")]
        for path, placeholder in placeholders:
            if len(placeholder) > SELECT_PLACEHOLDER_MAX:
                warnings.append({"code": "action_limit", "path": path,
                                 "message": (f"Placeholder is {len(placeholder)} "
                                             f"characters; Discord's limit is "
                                             f"{SELECT_PLACEHOLDER_MAX}.")})
    return warnings


def collect_warnings(state_rows: list, used: list, resolved_doc: dict,
                     action: dict = None, extra_limits: list = None) -> list:
    """Deterministic, pathed preview warnings. Order is fixed:

    1. product state (disabled, out of stock) per distinct product,
    2. token occurrences in recorded order (unknown token, unresolved product
       token, empty value) — presentation surfaces first, then action labels,
    3. message/action limit breaches (presentation_limit, action_limit),
    4. Discord-rule breaches of the RESOLVED payload (utils/embed_schema),
       which the publish path must treat as blockers — surfaced here as
       warnings because there is no publish yet.
    """
    warnings = []
    warnings.extend(_state_warnings(state_rows))
    warnings.extend(_occurrence_warnings(used))
    limits = list(extra_limits or [])
    embeds = (resolved_doc or {}).get("embeds")
    embed_count_invalid = isinstance(embeds, list) and len(embeds) > MESSAGE_EMBEDS_MAX
    if embed_count_invalid and not any(
            warning.get("code") == "presentation_limit"
            and warning.get("path") == "embeds" for warning in limits):
        limits.insert(0, {
            "code": "presentation_limit", "path": "embeds",
            "message": (f"The resolved design renders {len(embeds)} embeds; a Discord "
                        f"message allows up to {MESSAGE_EMBEDS_MAX}."),
        })
    warnings.extend(limits)
    if action:
        warnings.extend(_action_limit_warnings(action))

    # Custom-emoji markup on a surface Discord renders literally (embed title,
    # author, footer, field name). Reported AFTER the deterministic limit order
    # above so existing warning order is unchanged for every other design.
    plain_surface_sink = []
    flag_plain_surface_custom_emoji(embeds, plain_surface_sink)
    warnings.extend(plain_surface_sink)

    _ok, errors = validate_message(resolved_doc, [])
    for error in errors:
        # The dedicated rendered-count warning above is the authoritative,
        # mode-independent diagnosis. Do not bury it under the generic payload
        # error for the same condition.
        if embed_count_invalid and error.get("path") == "embeds":
            continue
        warnings.append({
            "code": "validation", "path": error.get("path") or "",
            "message": error.get("message") or "Invalid message payload.",
        })
    return warnings


# ── Design preview (the ONE assembly the publish path reuses) ───────────────

def preview_design(design: dict, rows_by_id: dict, currency: dict) -> dict:
    """Design draft + rows -> resolved presentation + purchase action.

    Returns the exact dict the publish path must reuse:
      {mode, content, embeds, action, warnings, tokens}

    Fixed mode policy (server policy, NOT a template language):
      per_product — embeds fan out once per roster product (paths
                    products.<i>.… for >1 product); content resolves against
                    the product only for a single-product roster.
      frame       — the presentation resolves once with no product context.
    """
    design = design if isinstance(design, dict) else {}
    presentation = design.get("presentation")
    presentation = presentation if isinstance(presentation, dict) else {}
    mode = presentation.get("mode")
    if mode not in PRESENTATION_MODES:
        mode = "per_product"
    # `mode` is draft metadata, not message content: strip it before the
    # template normalization so a legacy bare-embed presentation (neither
    # "content" nor "embeds" key) still becomes a one-embed message.
    doc_src = {k: v for k, v in presentation.items() if k != "mode"}
    doc = normalize_template_doc(doc_src)

    roster = [pid for pid in (design.get("products") or [])
              if isinstance(pid, int) and not isinstance(pid, bool)
              and pid in rows_by_id]
    used = []
    extra_limits = []

    if mode == "frame":
        resolved, frame_used = resolve_message(doc, {})
        used.extend(frame_used)
        content, embeds = resolved["content"], resolved["embeds"]
    elif len(roster) == 1:
        values = product_token_values(rows_by_id[roster[0]], currency)
        resolved, single_used = resolve_message(doc, values)
        used.extend(single_used)
        content, embeds = resolved["content"], resolved["embeds"]
    else:
        # per_product fan-out: shared content without product context, one
        # resolved card per roster product (order preserved).
        resolved_content, content_used = resolve_message(
            {"content": doc["content"], "embeds": []}, {})
        used.extend(content_used)
        content = resolved_content["content"]
        embeds = []
        for i, pid in enumerate(roster):
            values = product_token_values(rows_by_id[pid], currency)
            card, card_used = resolve_message(
                {"content": "", "embeds": doc["embeds"]}, values)
            for occurrence in card_used:
                occurrence["path"] = f"products.{i}." + occurrence["path"]
            used.extend(card_used)
            embeds.extend(card["embeds"])

    action = build_purchase_action(
        design.get("action"), rows_by_id, currency,
        context_id=design.get("id") or 0, used=used,
        action_warnings=extra_limits)

    state_rows = [rows_by_id[pid] for pid in roster]
    entry_ids = [e["product_id"] for e in action["entries"]]
    state_rows.extend(rows_by_id[pid] for pid in entry_ids if pid not in roster)

    values_out = {}
    if len(roster) == 1:
        values_out = product_token_values(rows_by_id[roster[0]], currency)

    return {
        "mode": mode,
        "content": content,
        "embeds": embeds,
        "action": action,
        "warnings": collect_warnings(state_rows, used,
                                     {"content": content, "embeds": embeds},
                                     action, extra_limits),
        "tokens": {"values": values_out, "used": used},
    }


def preview_message(template_doc, product: dict, currency: dict) -> dict:
    """Single-product convenience over preview_design() — kept so the
    "preview == publish" identity has one obvious per-product call shape."""
    product = product or {}
    pid = int(product.get("id") or 0)
    design = {
        "id": 0,
        "presentation": {"mode": "per_product", **normalize_template_doc(template_doc)},
        "products": [pid],
        "action": {"kind": "buttons", "entries": [{"product_id": pid}]},
    }
    return preview_design(design, {pid: product}, currency)
