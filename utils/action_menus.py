"""Action Sets and Action Select Menus — shared validation, serialization, and storage.

Storage reuses existing tables with ZERO schema changes:
  - ``guild_settings_kv``:
      * ``action_set:<set_id>``       — one row per guild-scoped Action Set
      * ``action_menu_msg:<msg_id>``  — one row per published message binding
  - ``embed_templates.data``:
      * carries optional ``action_select_menus`` and sanitized ``action_sets``
        definitions alongside existing ``content``, ``embeds``, ``buttons``,
        ``select_menus``, and ``panel_config`` keys.

Per-record namespaced keys in ``guild_settings_kv`` ensure:
  - Guild isolation via ``PRIMARY KEY (guild_id, key)`` on every read/write.
  - Concurrent updates to different Action Sets or published messages never
    overwrite each other or unrelated guild settings.
  - Startup restoration isolates malformed records per message.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import secrets
from typing import Any

import aiosqlite
import emoji as _emoji_lib

import database
from utils.discord_limits import (
    COMPONENT_ROWS_MAX,
    CUSTOM_ID_MAX,
    MESSAGE_CONTENT_MAX,
    SELECT_OPTION_DESCRIPTION_MAX,
    SELECT_OPTION_LABEL_MAX,
    SELECT_OPTION_VALUE_MAX,
    SELECT_OPTIONS_MAX,
    SELECT_OPTIONS_MIN,
    SELECT_PLACEHOLDER_MAX,
)

# ── Namespaced guild_settings_kv prefixes ──────────────────────────────
ACTION_SET_KEY_PREFIX = "action_set:"
ACTION_MENU_MSG_KEY_PREFIX = "action_menu_msg:"
ACTION_SELECT_CUSTOM_ID_PREFIX = "act_sel_"

# ── Limits & constants ─────────────────────────────────────────────────
ACTION_SET_NAME_MAX = 100
ACTION_SET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_ACTIONS_PER_SET = 10
MAX_ACTION_SETS_PER_GUILD = 200
SUPPORTED_ACTION_TYPES = frozenset({"send_message"})

CUSTOM_EMOJI_RE = re.compile(r"^<(a?):([a-zA-Z0-9_]{2,32}):(\d{17,20})>$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _resolve_db_path(db_path: str | None = None) -> str:
    return str(db_path or database.DB_PATH)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def generate_action_set_id() -> str:
    return f"as_{secrets.token_hex(6)}"


def action_set_kv_key(set_id: str) -> str:
    return f"{ACTION_SET_KEY_PREFIX}{set_id}"


def action_menu_msg_kv_key(message_id: int | str) -> str:
    return f"{ACTION_MENU_MSG_KEY_PREFIX}{int(message_id)}"


def build_action_select_custom_id(message_id: int | str, row_index: int) -> str:
    cid = f"{ACTION_SELECT_CUSTOM_ID_PREFIX}{int(message_id)}_{int(row_index)}"
    if len(cid) > CUSTOM_ID_MAX:
        raise ValueError("Generated custom_id exceeds Discord's 100 character limit.")
    return cid


def build_action_select_draft_custom_id(row_index: int) -> str:
    return f"{ACTION_SELECT_CUSTOM_ID_PREFIX}draft_{int(row_index)}"


def parse_action_select_custom_id(custom_id: str) -> tuple[int | None, int | None]:
    """Parse ``act_sel_<message_id>_<row_index>`` -> ``(message_id, row_index)``."""
    if not isinstance(custom_id, str) or not custom_id.startswith(ACTION_SELECT_CUSTOM_ID_PREFIX):
        return None, None
    rest = custom_id[len(ACTION_SELECT_CUSTOM_ID_PREFIX):]
    parts = rest.split("_")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return int(parts[0]), int(parts[1])
    if len(parts) == 2 and parts[0] == "draft" and parts[1].isdigit():
        return None, int(parts[1])
    return None, None


# ── Emoji validation & serialization ───────────────────────────────────

def normalize_and_validate_emoji(raw_emoji: Any) -> tuple[str | None, dict | None, str | None]:
    """Validate an optional option emoji.

    Returns ``(canonical_str, discord_rest_dict, error_message)``.
    Accepts None/blank, ``<:name:id>``, ``<a:name:id>``, standard Unicode emoji,
    or a Discord partial emoji dict (``{"name": ..., "id": ..., "animated": ...}``).
    """
    if raw_emoji is None:
        return None, None, None

    if isinstance(raw_emoji, dict):
        e_id = raw_emoji.get("id")
        e_name = raw_emoji.get("name")
        e_anim = bool(raw_emoji.get("animated"))
        if e_id is not None and str(e_id).strip():
            raw_str = f"<{'a' if e_anim else ''}:{e_name or ''}:{str(e_id).strip()}>"
        elif e_name is not None:
            raw_str = str(e_name).strip()
        else:
            return None, None, None
    elif isinstance(raw_emoji, str):
        raw_str = raw_emoji.strip()
    else:
        return None, None, "Emoji must be a string or partial emoji object."

    if not raw_str:
        return None, None, None

    m = CUSTOM_EMOJI_RE.match(raw_str)
    if m:
        animated = bool(m.group(1))
        name = m.group(2)
        emoji_id = m.group(3)
        return raw_str, {"id": emoji_id, "name": name, "animated": animated}, None

    # Reject malformed angle-bracket custom emoji markup
    if "<" in raw_str or ">" in raw_str or ":" in raw_str:
        return None, None, (
            f"Invalid emoji format '{raw_str}'. Use a standard Unicode emoji or <:name:id> / <a:name:id>."
        )

    if len(raw_str) > 32:
        return None, None, "Emoji is too long."

    if not _emoji_lib.is_emoji(raw_str):
        return None, None, (
            f"Invalid emoji '{raw_str}'. Use a single standard Unicode emoji or <:name:id>."
        )

    return raw_str, {"name": raw_str}, None


# ── Action Set validation ──────────────────────────────────────────────

def validate_action_item(raw_action: Any, index: int) -> tuple[dict | None, str | None]:
    label = f"Action #{index + 1}"
    if not isinstance(raw_action, dict):
        return None, f"{label} must be an object."

    action_type = str(raw_action.get("type") or "").strip()
    if action_type not in SUPPORTED_ACTION_TYPES:
        return None, (
            f"{label} has unsupported type '{action_type or '(empty)'}'. "
            f"Supported action types: {', '.join(sorted(SUPPORTED_ACTION_TYPES))}."
        )

    if action_type == "send_message":
        message = raw_action.get("message")
        if not isinstance(message, str) or not message.strip():
            return None, f"{label} message content is required."
        if len(message) > MESSAGE_CONTENT_MAX:
            return None, (
                f"{label} message is {len(message)} characters; "
                f"Discord's limit is {MESSAGE_CONTENT_MAX}."
            )

        raw_public = raw_action.get("public", False)
        if not isinstance(raw_public, bool):
            return None, f"{label} 'public' must be a boolean (true or false)."

        raw_role_mentions = raw_action.get("allow_role_mentions", False)
        if not isinstance(raw_role_mentions, bool):
            return None, f"{label} 'allow_role_mentions' must be a boolean (true or false)."

        return {
            "type": "send_message",
            "message": message,
            "public": raw_public,
            "allow_role_mentions": raw_role_mentions,
        }, None

    return None, f"{label} type '{action_type}' is not implemented."


def validate_action_set_payload(
    payload: Any,
    *,
    require_id: bool = False,
) -> tuple[dict | None, str | None]:
    """Validate and sanitize an Action Set payload (stripped of any foreign keys)."""
    if not isinstance(payload, dict):
        return None, "Action Set payload must be an object."

    raw_id = payload.get("id")
    clean_id: str | None = None
    if raw_id is not None and str(raw_id).strip() != "":
        if not isinstance(raw_id, str) or not ACTION_SET_ID_RE.match(raw_id.strip()):
            return None, "Invalid Action Set ID format."
        clean_id = raw_id.strip()
    elif require_id:
        return None, "Action Set ID is required."

    raw_name = payload.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None, "Action Set name is required."
    name = raw_name.strip()
    if len(name) > ACTION_SET_NAME_MAX:
        return None, f"Action Set name cannot exceed {ACTION_SET_NAME_MAX} characters."
    if _CONTROL_CHAR_RE.search(name):
        return None, "Action Set name contains invalid control characters."

    raw_actions = payload.get("actions")
    if not isinstance(raw_actions, list) or len(raw_actions) == 0:
        return None, "Action Set must contain at least 1 action."
    if len(raw_actions) > MAX_ACTIONS_PER_SET:
        return None, f"Action Set can contain at most {MAX_ACTIONS_PER_SET} actions."

    clean_actions: list[dict] = []
    for idx, act in enumerate(raw_actions):
        norm_act, err = validate_action_item(act, idx)
        if err:
            return None, err
        clean_actions.append(norm_act)

    result: dict[str, Any] = {
        "name": name,
        "actions": clean_actions,
    }
    if clean_id is not None:
        result["id"] = clean_id
    return result, None


# ── Action Select Menu validation ──────────────────────────────────────

def validate_action_select_menus(
    menus: Any,
    *,
    guild_action_sets: dict[str, dict] | None = None,
    starting_row_index: int = 0,
    require_existing_action_sets: bool = True,
    inline_action_sets: dict[str, dict] | None = None,
) -> tuple[list[dict] | None, str | None]:
    """Validate Action Select Menus against Discord and Action Set rules.

    Parameters
    ----------
    menus:
        List of Action Select Menu dicts.
    guild_action_sets:
        Dict of ``{action_set_id: action_set_dict}`` belonging to THIS guild.
    starting_row_index:
        First Discord Action Row index available after existing Buttons and
        Role Select Menus. Combined total rows must stay <= 5.
    require_existing_action_sets:
        When True (sending/publishing), every option's ``action_set_id`` MUST
        exist in ``guild_action_sets`` and pass validation.
        When False (template saving), an ``action_set_id`` may resolve from
        either ``guild_action_sets`` or validated ``inline_action_sets``.
    """
    if menus is None:
        return [], None
    if not isinstance(menus, list):
        return None, "action_select_menus must be a list."
    if not menus:
        return [], None

    if starting_row_index < 0 or starting_row_index + len(menus) > COMPONENT_ROWS_MAX:
        return None, (
            f"Components exceed Discord's {COMPONENT_ROWS_MAX} Action Row limit "
            f"({starting_row_index} existing row(s) + {len(menus)} action select menu(s) = "
            f"{starting_row_index + len(menus)} rows)."
        )

    guild_sets = guild_action_sets or {}
    inline_sets = inline_action_sets or {}
    normalized_menus: list[dict] = []

    for m_idx, raw_menu in enumerate(menus):
        m_label = f"Action Select Menu #{m_idx + 1}"
        if not isinstance(raw_menu, dict):
            return None, f"{m_label} must be an object."

        row_index = starting_row_index + m_idx
        if not (0 <= row_index < COMPONENT_ROWS_MAX):
            return None, f"{m_label} row index {row_index} is outside Discord's 0-4 range."

        raw_placeholder = raw_menu.get("placeholder")
        if raw_placeholder is None:
            placeholder = "Choose an option..."
        elif isinstance(raw_placeholder, str):
            placeholder = raw_placeholder.strip() or "Choose an option..."
        else:
            return None, f"{m_label} placeholder must be text."
        if len(placeholder) > SELECT_PLACEHOLDER_MAX:
            return None, (
                f"{m_label} placeholder is {len(placeholder)} characters; "
                f"Discord's limit is {SELECT_PLACEHOLDER_MAX}."
            )

        raw_options = raw_menu.get("options")
        if not isinstance(raw_options, list) or len(raw_options) < SELECT_OPTIONS_MIN:
            return None, f"{m_label} must have at least {SELECT_OPTIONS_MIN} option."
        if len(raw_options) > SELECT_OPTIONS_MAX:
            return None, (
                f"{m_label} has {len(raw_options)} options; "
                f"Discord's limit is {SELECT_OPTIONS_MAX}."
            )

        seen_values: set[str] = set()
        normalized_options: list[dict] = []
        for o_idx, raw_opt in enumerate(raw_options):
            o_label_prefix = f"Option #{o_idx + 1} in {m_label}"
            if not isinstance(raw_opt, dict):
                return None, f"{o_label_prefix} must be an object."

            # Label
            opt_label_raw = raw_opt.get("label")
            if not isinstance(opt_label_raw, str) or not opt_label_raw.strip():
                return None, f"{o_label_prefix} requires a label."
            opt_label = opt_label_raw.strip()
            if len(opt_label) > SELECT_OPTION_LABEL_MAX:
                return None, (
                    f"{o_label_prefix} label is {len(opt_label)} characters; "
                    f"Discord's limit is {SELECT_OPTION_LABEL_MAX}."
                )

            # Stable option value (required, unique per menu)
            opt_val_raw = raw_opt.get("value")
            if not isinstance(opt_val_raw, str) or not opt_val_raw.strip():
                return None, f"{o_label_prefix} requires a stable option value."
            opt_value = opt_val_raw.strip()
            if len(opt_value) > SELECT_OPTION_VALUE_MAX:
                return None, (
                    f"{o_label_prefix} value is {len(opt_value)} characters; "
                    f"Discord's limit is {SELECT_OPTION_VALUE_MAX}."
                )
            if _CONTROL_CHAR_RE.search(opt_value):
                return None, f"{o_label_prefix} value contains invalid control characters."
            if opt_value in seen_values:
                return None, (
                    f"{m_label} contains duplicate option value '{opt_value}'. "
                    f"Every option in the same menu must have a unique value."
                )
            seen_values.add(opt_value)

            # Description (optional)
            raw_desc = raw_opt.get("description")
            opt_desc: str | None = None
            if raw_desc is not None and raw_desc != "":
                if not isinstance(raw_desc, str):
                    return None, f"{o_label_prefix} description must be text."
                cleaned_desc = raw_desc.strip()
                if len(cleaned_desc) > SELECT_OPTION_DESCRIPTION_MAX:
                    return None, (
                        f"{o_label_prefix} description is {len(cleaned_desc)} characters; "
                        f"Discord's limit is {SELECT_OPTION_DESCRIPTION_MAX}."
                    )
                opt_desc = cleaned_desc or None

            # Emoji (optional)
            emoji_str, emoji_discord, emoji_err = normalize_and_validate_emoji(raw_opt.get("emoji"))
            if emoji_err:
                return None, f"{o_label_prefix}: {emoji_err}"

            # Action Set association (required, never role_id)
            raw_set_id = raw_opt.get("action_set_id")
            if not isinstance(raw_set_id, str) or not raw_set_id.strip():
                return None, f"{o_label_prefix} must be linked to an Action Set."
            action_set_id = raw_set_id.strip()
            if not ACTION_SET_ID_RE.match(action_set_id):
                return None, f"{o_label_prefix} has an invalid Action Set ID '{action_set_id}'."

            if require_existing_action_sets:
                if action_set_id not in guild_sets:
                    return None, (
                        f"{o_label_prefix} references Action Set '{action_set_id}', "
                        f"which does not exist in this server."
                    )
                _, set_err = validate_action_set_payload(guild_sets[action_set_id], require_id=True)
                if set_err:
                    return None, f"{o_label_prefix} references an invalid Action Set: {set_err}"
            else:
                if action_set_id not in guild_sets and action_set_id not in inline_sets:
                    return None, (
                        f"{o_label_prefix} references unknown Action Set '{action_set_id}'."
                    )

            opt_entry: dict[str, Any] = {
                "value": opt_value,
                "label": opt_label,
                "action_set_id": action_set_id,
            }
            if opt_desc:
                opt_entry["description"] = opt_desc
            if emoji_str:
                opt_entry["emoji"] = emoji_str
                opt_entry["_emoji_discord"] = emoji_discord
            normalized_options.append(opt_entry)

        normalized_menus.append({
            "id": str(raw_menu.get("id") or f"act_menu_{m_idx + 1}")[:64],
            "row_index": row_index,
            "placeholder": placeholder,
            "min_values": 1,
            "max_values": 1,
            "options": normalized_options,
        })

    return normalized_menus, None


def build_discord_action_select_rows(
    normalized_menus: list[dict],
    *,
    message_id: int | None = None,
) -> list[dict]:
    """Serialize validated Action Select Menus into Discord Action Row JSON objects."""
    rows: list[dict] = []
    for menu in normalized_menus:
        row_idx = int(menu["row_index"])
        custom_id = (
            build_action_select_custom_id(message_id, row_idx)
            if message_id is not None
            else build_action_select_draft_custom_id(row_idx)
        )
        options_payload: list[dict] = []
        for opt in menu["options"]:
            opt_obj: dict[str, Any] = {
                "label": opt["label"],
                "value": opt["value"],
            }
            if opt.get("description"):
                opt_obj["description"] = opt["description"]
            emoji_discord = opt.get("_emoji_discord")
            if not emoji_discord and opt.get("emoji"):
                _, emoji_discord, _ = normalize_and_validate_emoji(opt["emoji"])
            if emoji_discord:
                opt_obj["emoji"] = emoji_discord
            options_payload.append(opt_obj)

        rows.append({
            "type": 1,
            "components": [{
                "type": 3,
                "custom_id": custom_id,
                "placeholder": menu["placeholder"],
                "min_values": 1,
                "max_values": 1,
                "options": options_payload,
            }],
        })
    return rows


def strip_internal_menu_fields(normalized_menus: list[dict]) -> list[dict]:
    """Produce a clean, storage/template-safe copy without transient ``_`` helper keys."""
    clean: list[dict] = []
    for menu in normalized_menus:
        clean_opts: list[dict] = []
        for opt in menu.get("options") or []:
            entry: dict[str, Any] = {
                "value": opt["value"],
                "label": opt["label"],
                "action_set_id": opt["action_set_id"],
            }
            if opt.get("description"):
                entry["description"] = opt["description"]
            if opt.get("emoji"):
                entry["emoji"] = opt["emoji"]
            clean_opts.append(entry)
        item: dict[str, Any] = {
            "id": menu.get("id") or f"act_menu_{len(clean) + 1}",
            "placeholder": menu.get("placeholder") or "Choose an option...",
            "min_values": 1,
            "max_values": 1,
            "options": clean_opts,
        }
        if "row_index" in menu:
            item["row_index"] = int(menu["row_index"])
        clean.append(item)
    return clean


def build_published_binding_record(
    guild_id: int,
    channel_id: int,
    message_id: int,
    normalized_menus: list[dict],
) -> dict:
    """Create the persisted binding record stored under ``action_menu_msg:<message_id>``."""
    menus_data: list[dict] = []
    for menu in normalized_menus:
        row_idx = int(menu["row_index"])
        clean_opts: list[dict] = []
        for opt in menu["options"]:
            entry: dict[str, Any] = {
                "value": opt["value"],
                "label": opt["label"],
                "action_set_id": opt["action_set_id"],
            }
            if opt.get("description"):
                entry["description"] = opt["description"]
            if opt.get("emoji"):
                entry["emoji"] = opt["emoji"]
            clean_opts.append(entry)
        menus_data.append({
            "row_index": row_idx,
            "custom_id": build_action_select_custom_id(message_id, row_idx),
            "placeholder": menu["placeholder"],
            "min_values": 1,
            "max_values": 1,
            "options": clean_opts,
        })
    return {
        "version": 1,
        "guild_id": int(guild_id),
        "channel_id": int(channel_id),
        "message_id": int(message_id),
        "menus": menus_data,
        "published_at": _now_iso(),
    }


def validate_published_binding_record(
    raw: Any,
    expected_guild_id: int | None = None,
    expected_message_id: int | None = None,
) -> dict | None:
    """Safely parse & validate a stored ``action_menu_msg:<id>`` JSON record."""
    if isinstance(raw, str):
        try:
            doc = json.loads(raw)
        except Exception:
            return None
    elif isinstance(raw, dict):
        doc = raw
    else:
        return None

    if not isinstance(doc, dict):
        return None
    try:
        guild_id = int(doc["guild_id"])
        channel_id = int(doc["channel_id"])
        message_id = int(doc["message_id"])
    except (KeyError, TypeError, ValueError):
        return None
    if guild_id <= 0 or channel_id <= 0 or message_id <= 0:
        return None
    if expected_guild_id is not None and guild_id != int(expected_guild_id):
        return None
    if expected_message_id is not None and message_id != int(expected_message_id):
        return None

    menus = doc.get("menus")
    if not isinstance(menus, list) or not menus or len(menus) > COMPONENT_ROWS_MAX:
        return None

    valid_menus: list[dict] = []
    seen_rows: set[int] = set()
    seen_cids: set[str] = set()
    for menu in menus:
        if not isinstance(menu, dict):
            return None
        try:
            row_idx = int(menu["row_index"])
        except (KeyError, TypeError, ValueError):
            return None
        if not (0 <= row_idx < COMPONENT_ROWS_MAX) or row_idx in seen_rows:
            return None
        custom_id = str(menu.get("custom_id") or "").strip()
        if not custom_id.startswith(ACTION_SELECT_CUSTOM_ID_PREFIX) or len(custom_id) > CUSTOM_ID_MAX:
            return None
        parsed_msg_id, parsed_row_idx = parse_action_select_custom_id(custom_id)
        if parsed_msg_id != message_id or parsed_row_idx != row_idx or custom_id in seen_cids:
            return None
        seen_rows.add(row_idx)
        seen_cids.add(custom_id)
        placeholder = str(menu.get("placeholder") or "Choose an option...").strip()[:SELECT_PLACEHOLDER_MAX]
        raw_opts = menu.get("options")
        if not isinstance(raw_opts, list) or not (SELECT_OPTIONS_MIN <= len(raw_opts) <= SELECT_OPTIONS_MAX):
            return None

        seen_vals: set[str] = set()
        valid_opts: list[dict] = []
        for opt in raw_opts:
            if not isinstance(opt, dict):
                return None
            val = str(opt.get("value") or "").strip()
            lbl = str(opt.get("label") or "").strip()
            as_id = str(opt.get("action_set_id") or "").strip()
            if not val or len(val) > SELECT_OPTION_VALUE_MAX or val in seen_vals:
                return None
            if not lbl or len(lbl) > SELECT_OPTION_LABEL_MAX:
                return None
            if not as_id or not ACTION_SET_ID_RE.match(as_id):
                return None
            seen_vals.add(val)
            entry: dict[str, Any] = {
                "value": val,
                "label": lbl,
                "action_set_id": as_id,
            }
            if opt.get("description"):
                entry["description"] = str(opt["description"]).strip()[:SELECT_OPTION_DESCRIPTION_MAX]
            if opt.get("emoji"):
                e_str, _, e_err = normalize_and_validate_emoji(opt["emoji"])
                if not e_err and e_str:
                    entry["emoji"] = e_str
            valid_opts.append(entry)

        valid_menus.append({
            "row_index": row_idx,
            "custom_id": custom_id,
            "placeholder": placeholder,
            "min_values": 1,
            "max_values": 1,
            "options": valid_opts,
        })

    return {
        "version": int(doc.get("version") or 1),
        "guild_id": guild_id,
        "channel_id": channel_id,
        "message_id": message_id,
        "menus": valid_menus,
        "published_at": doc.get("published_at"),
    }


# ── Guild-scoped KV persistence (ZERO schema changes) ──────────────────

async def list_action_sets(guild_id: int, *, db_path: str | None = None) -> list[dict]:
    """Return all valid Action Sets belonging strictly to ``guild_id``."""
    path = _resolve_db_path(db_path)
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            "SELECT key, value FROM guild_settings_kv WHERE guild_id = ? AND key LIKE ? ORDER BY key ASC",
            (int(guild_id), f"{ACTION_SET_KEY_PREFIX}%"),
        )
        rows = await cursor.fetchall()

    results: list[dict] = []
    for key, raw_val in rows:
        if not isinstance(key, str) or not key.startswith(ACTION_SET_KEY_PREFIX):
            continue
        set_id = key[len(ACTION_SET_KEY_PREFIX):]
        if not ACTION_SET_ID_RE.match(set_id):
            continue
        try:
            parsed = json.loads(raw_val) if raw_val else None
        except Exception:
            continue
        if not isinstance(parsed, dict):
            continue
        parsed["id"] = set_id
        clean, err = validate_action_set_payload(parsed, require_id=True)
        if err or not clean:
            continue
        clean["created_at"] = parsed.get("created_at")
        clean["updated_at"] = parsed.get("updated_at")
        results.append(clean)

    results.sort(key=lambda s: (s["name"].lower(), s["id"]))
    return results


async def get_action_set(
    guild_id: int,
    set_id: str,
    *,
    db_path: str | None = None,
) -> dict | None:
    """Fetch a single Action Set scoped strictly to ``guild_id``.

    Returns None if missing, belongs to another guild, or is malformed.
    """
    if not isinstance(set_id, str) or not ACTION_SET_ID_RE.match(set_id.strip()):
        return None
    clean_id = set_id.strip()
    path = _resolve_db_path(db_path)
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            "SELECT value FROM guild_settings_kv WHERE guild_id = ? AND key = ?",
            (int(guild_id), action_set_kv_key(clean_id)),
        )
        row = await cursor.fetchone()
    if not row or not row[0]:
        return None
    try:
        parsed = json.loads(row[0])
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    parsed["id"] = clean_id
    clean, err = validate_action_set_payload(parsed, require_id=True)
    if err or not clean:
        return None
    clean["created_at"] = parsed.get("created_at")
    clean["updated_at"] = parsed.get("updated_at")
    return clean


async def create_action_set(
    guild_id: int,
    payload: dict,
    *,
    db_path: str | None = None,
) -> tuple[dict | None, str | None]:
    """Create a brand new guild-scoped Action Set in ``guild_settings_kv``."""
    clean, err = validate_action_set_payload(payload, require_id=False)
    if err or not clean:
        return None, err or "Invalid Action Set payload."

    path = _resolve_db_path(db_path)
    now = _now_iso()
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cur = await db.execute(
                "SELECT COUNT(*) FROM guild_settings_kv WHERE guild_id = ? AND key LIKE ?",
                (int(guild_id), f"{ACTION_SET_KEY_PREFIX}%"),
            )
            count = int((await cur.fetchone())[0])
            if count >= MAX_ACTION_SETS_PER_GUILD:
                await db.execute("ROLLBACK")
                return None, f"This server has reached the limit of {MAX_ACTION_SETS_PER_GUILD} Action Sets."

            set_id = generate_action_set_id()
            key = action_set_kv_key(set_id)
            record = {
                "id": set_id,
                "name": clean["name"],
                "actions": clean["actions"],
                "created_at": now,
                "updated_at": now,
            }
            await db.execute(
                """
                INSERT INTO guild_settings_kv (guild_id, key, value, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (int(guild_id), key, json.dumps(record)),
            )
            await db.commit()
            return record, None
        except Exception:
            await db.execute("ROLLBACK")
            raise


async def update_action_set(
    guild_id: int,
    set_id: str,
    payload: dict,
    *,
    db_path: str | None = None,
) -> tuple[dict | None, str | None, int]:
    """Update an existing guild-scoped Action Set.

    Returns ``(updated_record, error_message, http_status)``.
    """
    if not isinstance(set_id, str) or not ACTION_SET_ID_RE.match(set_id.strip()):
        return None, "Invalid Action Set ID.", 400
    clean_id = set_id.strip()

    clean, err = validate_action_set_payload(payload, require_id=False)
    if err or not clean:
        return None, err or "Invalid Action Set payload.", 400

    path = _resolve_db_path(db_path)
    key = action_set_kv_key(clean_id)
    now = _now_iso()
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cur = await db.execute(
                "SELECT value FROM guild_settings_kv WHERE guild_id = ? AND key = ?",
                (int(guild_id), key),
            )
            existing_row = await cur.fetchone()
            if not existing_row:
                await db.execute("ROLLBACK")
                return None, "Action Set not found in this server.", 404

            created_at = now
            try:
                old_doc = json.loads(existing_row[0]) if existing_row[0] else {}
                if isinstance(old_doc, dict) and old_doc.get("created_at"):
                    created_at = old_doc["created_at"]
            except Exception:
                pass

            record = {
                "id": clean_id,
                "name": clean["name"],
                "actions": clean["actions"],
                "created_at": created_at,
                "updated_at": now,
            }
            await db.execute(
                """
                UPDATE guild_settings_kv
                SET value = ?, updated_at = CURRENT_TIMESTAMP
                WHERE guild_id = ? AND key = ?
                """,
                (json.dumps(record), int(guild_id), key),
            )
            await db.commit()
            return record, None, 200
        except Exception:
            await db.execute("ROLLBACK")
            raise


async def get_action_set_usage_map(
    guild_id: int,
    *,
    db_path: str | None = None,
) -> dict[str, list[str]]:
    """Map ``action_set_id -> sorted list of referencing message_ids`` for ``guild_id``."""
    path = _resolve_db_path(db_path)
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            "SELECT value FROM guild_settings_kv WHERE guild_id = ? AND key LIKE ?",
            (int(guild_id), f"{ACTION_MENU_MSG_KEY_PREFIX}%"),
        )
        rows = await cursor.fetchall()

    usage: dict[str, set[str]] = {}
    for (raw_val,) in rows:
        binding = validate_published_binding_record(raw_val, expected_guild_id=guild_id)
        if not binding:
            continue
        msg_str = str(binding["message_id"])
        for menu in binding["menus"]:
            for opt in menu["options"]:
                usage.setdefault(opt["action_set_id"], set()).add(msg_str)
    return {k: sorted(v) for k, v in usage.items()}


async def delete_action_set(
    guild_id: int,
    set_id: str,
    *,
    force: bool = False,
    db_path: str | None = None,
) -> tuple[bool, dict, int]:
    """Delete an Action Set scoped strictly to ``guild_id``.

    Blocks with 409 Conflict if referenced by published menus unless ``force=True``.
    """
    if not isinstance(set_id, str) or not ACTION_SET_ID_RE.match(set_id.strip()):
        return False, {"success": False, "error": "Invalid Action Set ID."}, 400
    clean_id = set_id.strip()

    path = _resolve_db_path(db_path)
    key = action_set_kv_key(clean_id)
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cur = await db.execute(
                "SELECT 1 FROM guild_settings_kv WHERE guild_id = ? AND key = ?",
                (int(guild_id), key),
            )
            if not await cur.fetchone():
                await db.execute("ROLLBACK")
                return False, {"success": False, "error": "Action Set not found in this server."}, 404

            # Check referencing published messages inside the same transaction
            m_cur = await db.execute(
                "SELECT value FROM guild_settings_kv WHERE guild_id = ? AND key LIKE ?",
                (int(guild_id), f"{ACTION_MENU_MSG_KEY_PREFIX}%"),
            )
            ref_msgs: set[str] = set()
            for (raw_val,) in await m_cur.fetchall():
                binding = validate_published_binding_record(raw_val, expected_guild_id=guild_id)
                if not binding:
                    continue
                for menu in binding["menus"]:
                    if any(opt["action_set_id"] == clean_id for opt in menu["options"]):
                        ref_msgs.add(str(binding["message_id"]))

            if ref_msgs and not force:
                await db.execute("ROLLBACK")
                sorted_refs = sorted(ref_msgs)
                return False, {
                    "success": False,
                    "error": (
                        f"This Action Set is referenced by {len(sorted_refs)} published "
                        f"Action Select Menu message(s). Confirm force deletion if you want to remove it."
                    ),
                    "requires_force": True,
                    "in_use_count": len(sorted_refs),
                    "referencing_message_ids": sorted_refs,
                }, 409

            await db.execute(
                "DELETE FROM guild_settings_kv WHERE guild_id = ? AND key = ?",
                (int(guild_id), key),
            )
            await db.commit()
            return True, {
                "success": True,
                "deleted_id": clean_id,
                "was_in_use": bool(ref_msgs),
                "referencing_message_ids": sorted(ref_msgs),
            }, 200
        except Exception:
            await db.execute("ROLLBACK")
            raise


async def save_published_action_menu_binding(
    guild_id: int,
    channel_id: int,
    message_id: int,
    normalized_menus: list[dict],
    *,
    db_path: str | None = None,
) -> dict:
    """Persist a published message's Action Select Menu binding atomically."""
    record = build_published_binding_record(guild_id, channel_id, message_id, normalized_menus)
    path = _resolve_db_path(db_path)
    key = action_menu_msg_kv_key(message_id)
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            INSERT INTO guild_settings_kv (guild_id, key, value, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(guild_id, key) DO UPDATE
            SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
            """,
            (int(guild_id), key, json.dumps(record)),
        )
        await db.commit()
    return record


async def delete_published_action_menu_binding(
    guild_id: int,
    message_id: int,
    *,
    db_path: str | None = None,
) -> None:
    path = _resolve_db_path(db_path)
    async with aiosqlite.connect(path) as db:
        await db.execute(
            "DELETE FROM guild_settings_kv WHERE guild_id = ? AND key = ?",
            (int(guild_id), action_menu_msg_kv_key(message_id)),
        )
        await db.commit()


async def get_published_action_menu_binding(
    guild_id: int,
    message_id: int,
    *,
    db_path: str | None = None,
) -> dict | None:
    path = _resolve_db_path(db_path)
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            "SELECT value FROM guild_settings_kv WHERE guild_id = ? AND key = ?",
            (int(guild_id), action_menu_msg_kv_key(message_id)),
        )
        row = await cursor.fetchone()
    if not row or not row[0]:
        return None
    return validate_published_binding_record(
        row[0],
        expected_guild_id=guild_id,
        expected_message_id=int(message_id),
    )


async def list_all_published_action_menu_rows(
    *,
    db_path: str | None = None,
) -> list[tuple[int, str, str]]:
    """Return raw ``(guild_id, key, value)`` rows for startup view restoration."""
    path = _resolve_db_path(db_path)
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            "SELECT guild_id, key, value FROM guild_settings_kv WHERE key LIKE ? ORDER BY guild_id ASC, key ASC",
            (f"{ACTION_MENU_MSG_KEY_PREFIX}%",),
        )
        rows = await cursor.fetchall()
    return [(int(r[0]), str(r[1]), r[2]) for r in rows]


def sanitize_template_action_sets(
    raw_action_sets: Any,
) -> tuple[dict[str, dict] | None, str | None]:
    """Validate & strip portable Action Set definitions embedded in a template.

    Supports either a list of Action Set objects or a dict mapping ``id -> obj``.
    Strips any ``guild_id`` or extraneous keys so imported templates can never
    smuggle cross-guild identifiers or unsupported action types.
    """
    if raw_action_sets is None:
        return {}, None
    items: list[tuple[str | None, Any]] = []
    if isinstance(raw_action_sets, list):
        items = [(None, item) for item in raw_action_sets]
    elif isinstance(raw_action_sets, dict):
        items = [(str(k), v) for k, v in raw_action_sets.items()]
    else:
        return None, "action_sets must be a list or object."

    cleaned: dict[str, dict] = {}
    for key_id, raw_item in items:
        if not isinstance(raw_item, dict):
            return None, "Each Action Set definition in a template must be an object."
        candidate = dict(raw_item)
        # Never trust any foreign guild_id inside a template
        candidate.pop("guild_id", None)
        if not candidate.get("id") and key_id:
            candidate["id"] = key_id
        norm, err = validate_action_set_payload(candidate, require_id=True)
        if err or not norm:
            return None, f"Invalid Action Set in template: {err}"
        # Keep any key the caller put on an action: the validated values win,
        # but a template that carries an extra field gets it back.
        raw_actions = candidate.get("actions")
        raw_list = raw_actions if isinstance(raw_actions, list) else []
        actions = []
        for index, norm_action in enumerate(norm["actions"]):
            extra = raw_list[index] if index < len(raw_list) and isinstance(raw_list[index], dict) else {}
            merged = {key: value for key, value in extra.items() if key != "type"}
            merged.update(norm_action)
            actions.append(merged)
        cleaned[norm["id"]] = {
            "id": norm["id"],
            "name": norm["name"],
            "actions": actions,
        }
    return cleaned, None
