import os
import re
import io
import time
import json
import base64
import errno
import fcntl
import stat
import tempfile
import secrets
import shutil
from functools import wraps
import aiosqlite
import requests as _req
from flask import jsonify, request
from database import DB_PATH
from dashboard.utils.async_utils import run_async
from dashboard.permissions import (
    get_session_guild_id, log_action, require_api_permission, LEVEL_OWNER,
)
from dashboard.api import api_bp
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, quote
from utils.discord_limits import (ATTACHMENTS_MAX, CLOUD_ATTACHMENT_TOTAL_BYTES_MAX,
                                  CLOUD_UPLOAD_REQUEST_BYTES_MAX, MESSAGE_REQUEST_BYTES_MAX, guild_attachment_file_bytes)
from utils import app_emoji_cache
from utils.embed_schema import footer_error
from utils.emoji import parse_emoji_input
from utils.action_menus import (
    ACTION_SELECT_CUSTOM_ID_PREFIX,
    action_menu_msg_kv_key,
    build_action_select_custom_id,
    build_discord_action_select_rows,
    build_published_binding_record,
    create_action_set,
    delete_action_set,
    delete_published_action_menu_binding,
    get_action_set,
    get_action_set_usage_map,
    list_action_sets,
    sanitize_template_action_sets,
    strip_internal_menu_fields,
    update_action_set,
    validate_action_select_menus,
)

# ── Embed Builder v2 — Composer (Content + multi-Embed + Attachments) ──────
#
# The dashboard Embed Builder previously only supported building ONE embed
# and either saving it as a template (embed_templates: {guild_id, name,
# data}) or copying its JSON — actually sending anything to Discord only
# ever happened Discord-side, via /embed_send loading a saved template
# (cogs/embedbuilder.py).
#
# This adds the missing "compose and send right now" path: a plain
# message content field, up to 10 embeds, and up to 10 real file
# attachments, sent directly to a chosen channel via Discord's REST API
# using the bot token — same "call Discord directly from the Flask
# process" pattern dashboard/api/botprofile.py's apply_bot_profile_via_rest
# and dashboard/api/moderation.py's quick-action route already use.
#
# Browser files reach this route as multipart uploads. Werkzeug may spool
# large files to temporary disk; file streams are forwarded to cloud storage.
# Attachment bytes are not persisted in the application database.
#
# embed_templates.data now stores the WHOLE message
# ({"content": "...", "embeds": [...]}) instead of a single embed dict.
# cogs/embedbuilder.py's /embed_send and /embed_list are updated to
# understand both the new shape and legacy single-embed rows saved
# before this change, so old templates keep working.

MAX_EMBEDS = 10
MAX_ATTACHMENTS = ATTACHMENTS_MAX


def _validate_embeds(embeds) -> tuple[bool, str]:
    if not isinstance(embeds, list):
        return False, "embeds must be a list"
    if len(embeds) > MAX_EMBEDS:
        return False, f"A message can carry at most {MAX_EMBEDS} embeds"
    for e in embeds:
        if not isinstance(e, dict):
            return False, "Each embed must be an object"
    return True, ""


def _footer_errors(embeds, files_by_name) -> str | None:
    for i, embed in enumerate(embeds):
        err = footer_error(embed, files_by_name)
        if err:
            return err.replace("Embed", f"Embed {i + 1}", 1)
    return None


# The keys a template request uses for the message itself. Anything else in
# the body belongs to a bare embed (when `flat` is set) or is a key this route
# has no field for and must store back untouched.
STRUCTURAL_KEYS = {
    "name", "flat", "content", "embeds", "buttons", "select_menus",
    "panel_config", "action_select_menus", "action_sets",
}

THREAD_CHANNEL_TYPES = (10, 11, 12)  # announcement / public / private threads


def _resolve_destination(guild_id: int, channel_id: str, bot_token: str):
    """
    Resolve a saved destination ID against Discord at send time (never an
    in-memory cached object). Returns (ok, error, status, meta) where meta is
    {"is_thread", "raw_type", "archived", "locked", "name"} for threads and
    channels alike. Fail-closed on DM/cross-guild/malformed/upstream errors.
    Supports guild channels and threads (both carry guild_id in
    GET /channels/{channel_id}); deleted destinations and threads the bot
    cannot access surface as 404 from Discord.
    """
    meta = {"is_thread": False, "raw_type": None, "archived": False,
            "locked": False, "name": ""}
    try:
        ch_resp = _req.get(
            f"https://discord.com/api/v10/channels/{channel_id}",
            headers={"Authorization": f"Bot {bot_token}"},
            timeout=8,
        )
    except Exception as exc:
        return False, f"Unable to verify target channel with Discord ({type(exc).__name__})", 502, meta

    if ch_resp.status_code == 200:
        try:
            ch_data = ch_resp.json()
        except Exception:
            return False, "Malformed channel metadata from Discord", 502, meta
        if not isinstance(ch_data, dict):
            return False, "Malformed channel metadata from Discord", 502, meta
        ch_guild = str(ch_data.get("guild_id") or "").strip()
        if not ch_guild or ch_guild != str(guild_id):
            return False, "Target channel does not belong to the selected server", 403, meta
        raw_type = ch_data.get("type")
        meta["raw_type"] = raw_type if type(raw_type) is int else None
        meta["name"] = str(ch_data.get("name") or "")
        if meta["raw_type"] in THREAD_CHANNEL_TYPES:
            tmeta = ch_data.get("thread_metadata") or {}
            meta["is_thread"] = True
            meta["archived"] = bool(tmeta.get("archived"))
            meta["locked"] = bool(tmeta.get("locked"))
        return True, None, 200, meta

    if ch_resp.status_code == 403:
        return False, "Nero cannot access the selected channel or thread in this server", 403, meta
    if ch_resp.status_code == 404:
        return False, "Selected channel or thread was not found in Discord (it may have been deleted, or Nero cannot access it)", 404, meta
    return False, f"Unable to verify target channel ownership (Discord {ch_resp.status_code})", 502, meta


def _verify_channel_in_guild(guild_id: int, channel_id: str, bot_token: str) -> tuple[bool, str | None, int]:
    ok, err, status, _meta = _resolve_destination(guild_id, channel_id, bot_token)
    return ok, err, status


def _prepare_thread_destination(channel_id: str, bot_token: str, meta: dict):
    """
    Make an archived thread deliverable, explicitly and only when allowed.
    Returns (ok, error, status, unarchived).

    Discord semantics (official docs): sending a message auto-unarchives an
    unlocked thread; locked threads can only be unarchived with MANAGE_THREADS
    (PATCH archived=false). We unarchive explicitly first so failures are
    attributable: a locked thread we cannot unarchive is a hard, explicit
    error — never a silent retry that Discord will reject, and never a
    fallback to the parent channel. For unlocked archived threads, if the
    explicit unarchive is refused we still attempt the send (Discord
    auto-unarchives on send when the bot may send in threads) and let its
    result decide. After a successful unarchive we best-effort extend
    auto_archive_duration to the maximum (10080) so the thread does not
    re-archive before the next delivery; failure there is ignored.
    """
    if not meta.get("is_thread") or not meta.get("archived"):
        return True, None, 200, False
    headers = {"Authorization": f"Bot {bot_token}", "Content-Type": "application/json"}
    try:
        resp = _req.patch(
            f"https://discord.com/api/v10/channels/{channel_id}",
            headers=headers, json={"archived": False}, timeout=10)
    except Exception as exc:
        if meta.get("locked"):
            return False, f"Thread destination is locked and archived, and Nero could not unarchive it ({type(exc).__name__}). Give Nero the Manage Threads permission, or unlock the thread, then retry.", 502, False
        return True, None, 200, False
    if resp.status_code == 404:
        return False, "Selected thread was not found in Discord (it may have been deleted)", 404, False
    if not (200 <= resp.status_code < 300):
        if meta.get("locked"):
            return False, "Thread destination is locked and archived, and Nero cannot unarchive it. Give Nero the Manage Threads permission, or unlock the thread, then retry.", 403, False
        return True, None, 200, False
    # Best effort; record whether Discord actually accepted it so the UI never
    # promises a 7-day window that was not confirmed.
    meta["auto_archive_extended"] = False
    try:
        ext = _req.patch(
            f"https://discord.com/api/v10/channels/{channel_id}",
            headers=headers, json={"auto_archive_duration": 10080}, timeout=10)
        meta["auto_archive_extended"] = 200 <= ext.status_code < 300
    except Exception:
        pass
    return True, None, 200, True


def _guild_upload_limit(guild_id, token):
    try:
        response = _req.get(f"https://discord.com/api/v10/guilds/{guild_id}",
                            headers={"Authorization": f"Bot {token}"}, timeout=8)
        data = response.json() if response.status_code == 200 else None
        if isinstance(data, dict) and str(data.get("id")) == str(guild_id):
            tier = data.get("premium_tier")
            if type(tier) is int and tier in (0, 1, 2, 3):
                return guild_attachment_file_bytes(tier), True
    except Exception:
        pass
    return guild_attachment_file_bytes(None), False


@api_bp.route("/embedbuilder/upload-limit", methods=["GET"])
@require_api_permission(LEVEL_OWNER)
def api_embedbuilder_upload_limit():
    token = os.getenv("DISCORD_TOKEN", "")
    limit, verified = _guild_upload_limit(get_session_guild_id(), token) if token else (guild_attachment_file_bytes(None), False)
    return jsonify({"file_bytes_max": limit, "total_bytes_max": CLOUD_ATTACHMENT_TOTAL_BYTES_MAX, "verified": verified})


def _cleanup_uploads(uploads, token):
    for item in uploads:
        name = item.get("upload_filename") if isinstance(item, dict) else None
        if (not isinstance(name, str) or not name or len(name) > 2048
                or any(part in ("", ".", "..") for part in name.split("/"))):
            continue
        try:
            _req.delete("https://discord.com/api/v10/attachments/" + quote(name, safe="/"),
                        headers={"Authorization": f"Bot {token}"}, timeout=8, allow_redirects=False)
        except Exception:
            pass  # Best effort; never disclose signed URLs or tokens.


def _upload_url_safe(url):
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (parts.scheme == "https" and not parts.username and not parts.password
                and parts.port in (None, 443)
                and host == "discord-attachments-uploads-prd.storage.googleapis.com")
    except ValueError:
        return False


def _limit_concurrent_embed_upload(f):
    """One V1 send per shared temp filesystem, including multipart parsing.

    Keep the lock file in place: unlinking it would allow simultaneous locks on
    different inodes. flock releases automatically if a worker exits. Different
    replicas or isolated /tmp mounts are independent resource domains.
    """
    @wraps(f)
    def guarded(*args, **kwargs):
        fd = None
        locked = False
        try:
            path = os.path.join(tempfile.gettempdir(), "nero-embedbuilder-upload.lock")
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return jsonify({"success": False, "error": "Upload guard unavailable. Try again later."}), 503
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    response = jsonify({"success": False, "error": "Another Embed Builder upload is in progress. Please retry shortly."})
                    response.headers["Retry-After"] = "5"
                    return response, 429
                return jsonify({"success": False, "error": "Upload guard unavailable. Try again later."}), 503
            return f(*args, **kwargs)
        except OSError:
            if locked:
                raise
            return jsonify({"success": False, "error": "Upload guard unavailable. Try again later."}), 503
        finally:
            if locked:
                try:
                    # Close parsed spool files before allowing the next request.
                    # Do not touch request.files when parsing never happened.
                    actual_request = request._get_current_object()
                    if "files" in actual_request.__dict__:
                        actual_request.close()
                finally:
                    os.close(fd)  # Closing the descriptor releases flock.
            elif fd is not None:
                os.close(fd)
    return guarded


class _MultipartRequestTooLarge(Exception):
    pass


def _send_small_multipart(channel_id, bot_token, payload, file_info):
    """Official Create Message fallback; disk-spooled and bounded by caller."""
    boundary = "nero-" + secrets.token_hex(24)
    with tempfile.TemporaryFile(mode="w+b") as body:
        def write(text):
            body.write(text.encode("utf-8"))

        write(f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
              'Content-Type: application/json\r\n\r\n')
        write(json.dumps(payload, ensure_ascii=True))
        write('\r\n')
        for i, (file, name, _) in enumerate(file_info):
            quoted = name.replace('"', r'\"')
            write(f'--{boundary}\r\nContent-Disposition: form-data; name="files[{i}]"; filename="{quoted}"\r\n'
                  'Content-Type: application/octet-stream\r\n\r\n')
            file.stream.seek(0)
            shutil.copyfileobj(file.stream, body, length=64 * 1024)
            write('\r\n')
        write(f'--{boundary}--\r\n')
        size = body.tell()
        # Discord's official Create Message request cap is 25 MiB.
        if size > MESSAGE_REQUEST_BYTES_MAX:
            raise _MultipartRequestTooLarge
        body.seek(0)
        return _req.post(f"https://discord.com/api/v10/channels/{channel_id}/messages",
                         headers={"Authorization": f"Bot {bot_token}",
                                  "Content-Type": f"multipart/form-data; boundary={boundary}",
                                  "Content-Length": str(size)},
                         data=body, timeout=30, allow_redirects=False)


@api_bp.route("/embedbuilder/send", methods=["POST"])
@require_api_permission(LEVEL_OWNER)
@_limit_concurrent_embed_upload
def api_embedbuilder_send():
    req_start_ts = time.time()
    guild_id = get_session_guild_id()

    # Enforce before multipart parsing/spooling. Reject unknown-length bodies:
    # Flask 3.0 has no per-request max_content_length setter.
    if request.content_length is None:
        return jsonify({"success": False, "error": "Upload requires a Content-Length header."}), 411
    if request.content_length > CLOUD_UPLOAD_REQUEST_BYTES_MAX:
        return jsonify({"success": False, "error": "Upload request exceeds the 101 MiB limit."}), 413

    channel_id = request.form.get("channel_id") or (request.json or {}).get("channel_id") if request.is_json else request.form.get("channel_id")
    payload_raw = request.form.get("payload_json")
    if not channel_id:
        return jsonify({"success": False, "error": "Pick a destination channel or thread to send to"})
    channel_id = str(channel_id).strip()
    if not channel_id.isascii() or not channel_id.isdigit() or len(channel_id) > 19 or not (0 < int(channel_id) <= 2**63 - 1):
        return jsonify({"success": False, "error": "Invalid Discord channel ID"}), 400
    if not payload_raw:
        return jsonify({"success": False, "error": "Missing message payload"})

    try:
        payload = json.loads(payload_raw)
    except Exception:
        return jsonify({"success": False, "error": "Malformed payload_json"})

    if not isinstance(payload, dict) or (payload.get("content") is not None and not isinstance(payload.get("content"), str)):
        return jsonify({"success": False, "error": "Invalid message payload."}), 400
    content = (payload.get("content") or "").strip()
    embeds  = payload.get("embeds") or []

    ok, err = _validate_embeds(embeds)
    if not ok:
        return jsonify({"success": False, "error": err})

    files = request.files.getlist("files")
    if len(files) > MAX_ATTACHMENTS:
        return jsonify({"success": False,
                        "error": f"A message can carry at most {MAX_ATTACHMENTS} attachments"})
    file_info = []
    names = set()
    for f in files:
        name = f.filename or ""
        if (not name or len(name) > 1024 or name in (".", "..") or "/" in name or "\\" in name
                or any(ord(c) < 32 or ord(c) == 127 for c in name) or name in names):
            return jsonify({"success": False, "error": "Attachments must have distinct, valid filenames."}), 400
        names.add(name)
        f.stream.seek(0, os.SEEK_END)
        size = f.stream.tell()
        f.stream.seek(0)
        file_info.append((f, name, size))
    if sum(info[2] for info in file_info) > CLOUD_ATTACHMENT_TOTAL_BYTES_MAX:
        return jsonify({"success": False, "error": "Attachments exceed the 100 MiB total limit."}), 413
    for embed in embeds:
        for field, key in (("image", "url"), ("thumbnail", "url"),
                           ("author", "icon_url"), ("footer", "icon_url")):
            value = embed.get(field)
            url = value.get(key) if isinstance(value, dict) else None
            if isinstance(url, str) and url.startswith("attachment://") and url[len("attachment://"):] not in names:
                return jsonify({"success": False, "error": "An embed references an attachment that is not present."}), 400

    err = _footer_errors(embeds, names)
    if err:
        return jsonify({"success": False, "error": err}), 400

    if not content and not embeds and not files:
        return jsonify({"success": False, "error": "Nothing to send — add content, an embed, or an attachment"})

    bot_token = os.getenv("DISCORD_TOKEN", "")
    if not bot_token:
        return jsonify({"success": False, "error": "Bot token not configured"})

    discord_payload = {}
    if content:
        discord_payload["content"] = content
    if embeds:
        discord_payload["embeds"] = embeds

    # Discord deduplicates enforce_nonce only within its recent-message window.
    nonce = payload.get("nonce")
    if nonce:
        discord_payload["nonce"] = str(nonce)[:25]
        discord_payload["enforce_nonce"] = True

    buttons = payload.get("buttons") or []
    select_menus = payload.get("select_menus") or []
    action_select_menus = payload.get("action_select_menus") or []
    panel_config = payload.get("panel_config") or {}

    if not isinstance(buttons, list):
        return jsonify({"success": False, "error": "buttons must be a list"}), 400
    if not isinstance(select_menus, list):
        return jsonify({"success": False, "error": "select_menus must be a list"}), 400
    if not isinstance(action_select_menus, list):
        return jsonify({"success": False, "error": "action_select_menus must be a list"}), 400

    from dashboard.utils.role_validation import validate_assignable_role

    # Validate buttons & role assignments if present
    if buttons:
        if len(buttons) > 25:
            return jsonify({"success": False, "error": "A message can carry at most 25 buttons (5 Action Rows of 5 buttons)"}), 400

        for btn in buttons:
            role_id = btn.get("role_id") or btn.get("role")
            if not role_id or not str(role_id).strip().isdigit():
                return jsonify({"success": False, "error": "Each button must be assigned a valid Discord role"}), 400
            valid, err = validate_assignable_role(guild_id, str(role_id))
            if not valid:
                return jsonify({"success": False, "error": f"Invalid Button Role ({role_id}): {err}"}), 400

    # Validate role select menus & role assignments if present
    if select_menus:
        if len(select_menus) > 5:
            return jsonify({"success": False, "error": "A message can carry at most 5 select menus (1 per Action Row)"}), 400

        for s_idx, sm in enumerate(select_menus):
            options = sm.get("options") or []
            if not options or len(options) == 0:
                return jsonify({"success": False, "error": f"Select menu #{s_idx + 1} must have at least 1 option"}), 400
            if len(options) > 25:
                return jsonify({"success": False, "error": f"Select menu #{s_idx + 1} exceeds 25 options limit"}), 400

            for opt_idx, opt in enumerate(options):
                role_id = opt.get("role_id") or opt.get("value")
                if not role_id or not str(role_id).strip().isdigit():
                    return jsonify({"success": False, "error": f"Option #{opt_idx + 1} in select menu #{s_idx + 1} must be assigned a valid Discord role"}), 400
                valid, err = validate_assignable_role(guild_id, str(role_id))
                if not valid:
                    return jsonify({"success": False, "error": f"Invalid Select Option Role ({role_id}): {err}"}), 400

    # Check total Action Rows limit across Buttons + Role Select Menus + Action Select Menus (max 5 Action Rows)
    btn_row_count = (len(buttons) + 4) // 5 if buttons else 0
    sel_row_count = len(select_menus) if select_menus else 0
    act_sel_row_count = len(action_select_menus) if action_select_menus else 0
    total_row_count = btn_row_count + sel_row_count + act_sel_row_count
    if total_row_count > 5:
        return jsonify({
            "success": False,
            "error": (
                f"Components exceed Discord's 5 Action Row limit "
                f"({btn_row_count} button row(s) + {sel_row_count} role select menu(s) + "
                f"{act_sel_row_count} action select menu(s) = {total_row_count} rows)"
            ),
        }), 400

    # Validate Action Select Menus & guild-scoped Action Set references (never touches role validation)
    normalized_action_menus = []
    if action_select_menus:
        guild_action_sets_list = run_async(list_action_sets(guild_id))
        guild_action_sets_map = {s["id"]: s for s in guild_action_sets_list}
        normalized_action_menus, act_err = validate_action_select_menus(
            action_select_menus,
            guild_action_sets=guild_action_sets_map,
            starting_row_index=btn_row_count + sel_row_count,
            require_existing_action_sets=True,
        )
        if act_err or normalized_action_menus is None:
            return jsonify({"success": False, "error": act_err or "Invalid Action Select Menu configuration"}), 400

    style_map = {
        "blurple": 1, "primary": 1, 1: 1,
        "gray": 2, "grey": 2, "secondary": 2, 2: 2,
        "green": 3, "success": 3, 3: 3,
        "red": 4, "danger": 4, 4: 4
    }

    action_rows = []
    # 1. Build button action rows
    for chunk_idx, i in enumerate(range(0, min(len(buttons), 25), 5)):
        chunk = buttons[i:i+5]
        row_components = []
        for b_idx, btn in enumerate(chunk):
            b_role = str(btn.get("role_id") or btn.get("role") or "").strip()
            b_label = str(btn.get("label") or "Role").strip()[:80]
            b_style = style_map.get(btn.get("color") or btn.get("style"), 1)
            b_custom_id = f"rr_{b_role}_draft_{chunk_idx}_{b_idx}"
            comp = {
                "type": 2,
                "style": b_style,
                "label": b_label,
                "custom_id": b_custom_id
            }
            if btn.get("emoji"):
                raw_em = str(btn.get("emoji")).strip()
                em_match = re.match(r"^<(a?):(\w+):(\d+)>$", raw_em)
                if em_match:
                    comp["emoji"] = {"id": em_match.group(3), "name": em_match.group(2), "animated": bool(em_match.group(1))}
                else:
                    comp["emoji"] = {"name": raw_em}
            row_components.append(comp)
        action_rows.append({"type": 1, "components": row_components})

    # 2. Build select menu action rows
    for s_idx, sm in enumerate(select_menus):
        row_idx = len(action_rows)
        s_custom_id = f"rr_sel_draft_{row_idx}"
        s_placeholder = str(sm.get("placeholder") or "Select a role...").strip()[:150]
        options_list = []
        for opt in (sm.get("options") or [])[:25]:
            opt_role = str(opt.get("role_id") or opt.get("value") or "").strip()
            opt_label = str(opt.get("label") or "Role Option").strip()[:100]
            opt_desc = str(opt.get("description") or "").strip()[:100] if opt.get("description") else None
            opt_comp = {
                "label": opt_label,
                "value": opt_role
            }
            if opt_desc:
                opt_comp["description"] = opt_desc
            if opt.get("emoji"):
                raw_em = str(opt.get("emoji")).strip()
                em_match = re.match(r"^<(a?):(\w+):(\d+)>$", raw_em)
                if em_match:
                    opt_comp["emoji"] = {"id": em_match.group(3), "name": em_match.group(2), "animated": bool(em_match.group(1))}
                else:
                    opt_comp["emoji"] = {"name": raw_em}
            options_list.append(opt_comp)

        sel_comp = {
            "type": 3,
            "custom_id": s_custom_id,
            "placeholder": s_placeholder,
            "min_values": 1,
            "max_values": 1,
            "options": options_list
        }
        action_rows.append({"type": 1, "components": [sel_comp]})

    # 3. Build Action Select Menu action rows
    if normalized_action_menus:
        action_rows.extend(build_discord_action_select_rows(normalized_action_menus))

    if action_rows:
        discord_payload["components"] = action_rows

    ch_ok, ch_err, ch_status, dest_meta = _resolve_destination(guild_id, channel_id, bot_token)
    if not ch_ok:
        return jsonify({"success": False, "error": ch_err}), ch_status

    # Ordinary message sends target text/news channels and threads only.
    # Voice/stage/forum/media parents and categories are rejected here
    # server-side (the picker filters them too, but the client is not
    # trusted); a Forum parent is never silently treated as a thread.
    # Only a positively-identified unsupported type is rejected:
    # _resolve_destination yields raw_type=None for payloads without a
    # usable type field (real Discord channel objects always carry an
    # int type, so voice/forum/etc. are always caught above; the None
    # path preserves the pre-existing ordinary-channel contract).
    _dest_type = dest_meta.get("raw_type")
    if type(_dest_type) is int and _dest_type not in (0, 5, 10, 11, 12):
        _type_labels = {1: "a DM", 2: "a voice channel", 3: "a group DM",
                        4: "a category", 13: "a stage channel",
                        15: "a forum channel", 16: "a media channel"}
        _label = _type_labels.get(dest_meta.get("raw_type"), "an unsupported channel type")
        return jsonify({"success": False, "error": f"That destination is {_label} — the Embed Builder can only send to text/news channels and threads."}), 400

    # Thread destinations: resolve archived/locked state at send time and
    # unarchive when necessary and permitted. No parent-channel fallback,
    # no success reported unless Discord actually accepts the message below.
    # Pure request validation (per-file size) runs BEFORE the thread is
    # touched, so a request that is going to be rejected never reopens or
    # reconfigures the destination.
    file_limit = None
    if files:
        file_limit, _ = _guild_upload_limit(guild_id, bot_token)
        for _, name, size in file_info:
            if size > file_limit:
                return jsonify({"success": False, "error": f"{name} exceeds this server's per-file limit of {file_limit // (1024 * 1024)} MiB."}), 400

    thread_unarchived = False
    if dest_meta.get("is_thread"):
        th_ok, th_err, th_status, thread_unarchived = _prepare_thread_destination(
            channel_id, bot_token, dest_meta)
        if not th_ok:
            return jsonify({"success": False, "error": th_err}), th_status

    uploads = []
    use_multipart = False
    if files:
        # (per-file limit already enforced above, before any thread mutation)
        # The official multipart fallback is allowed only within the legacy file
        # budget, before any file PUT or message creation. Its complete body
        # is checked separately against Discord's 25 MiB request limit.
        can_fallback = sum(size for _, _, size in file_info) <= MESSAGE_REQUEST_BYTES_MAX
        try:
            url_response = _req.post(
                f"https://discord.com/api/v10/channels/{channel_id}/attachments",
                headers={"Authorization": f"Bot {bot_token}"},
                json={"files": [{"id": str(i), "filename": name, "file_size": size,
                                  "original_content_type": f.mimetype or "application/octet-stream"}
                                 for i, (f, name, size) in enumerate(file_info)]}, timeout=15, allow_redirects=False)
        except _req.exceptions.RequestException:
            if not can_fallback:
                return jsonify({"success": False, "error": "Discord upload URL request failed or timed out."}), 502
            use_multipart = True
        except Exception:
            return jsonify({"success": False, "error": "Discord upload URL request failed."}), 502
        if not use_multipart and url_response.status_code not in (200, 201):
            if can_fallback and (url_response.status_code in (403, 404, 405) or url_response.status_code >= 500):
                use_multipart = True
            else:
                return jsonify({"success": False, "error": f"Discord could not create upload URLs ({url_response.status_code})."}), 502
        if not use_multipart:
            try:
                result = url_response.json()
                uploads = result.get("attachments", []) if isinstance(result, dict) else []
                if not isinstance(uploads, list):
                    uploads = []
                by_id = {str(u.get("id")): u for u in uploads if isinstance(u, dict)}
                if (len(uploads) != len(file_info) or len(by_id) != len(file_info)
                        or any(str(i) not in by_id for i in range(len(file_info)))
                        or any(not _upload_url_safe(u.get("upload_url")) or not isinstance(u.get("upload_filename"), str)
                               or not u.get("upload_filename") for u in by_id.values())):
                    _cleanup_uploads(uploads, bot_token)
                    return jsonify({"success": False, "error": "Discord returned invalid upload information."}), 502
                for i, (f, name, size) in enumerate(file_info):
                    uploaded = _req.put(by_id[str(i)]["upload_url"], data=f.stream,
                                        headers={"Content-Type": f.mimetype or "application/octet-stream", "Content-Length": str(size)},
                                        timeout=(10, 180), allow_redirects=False)
                    if not 200 <= uploaded.status_code < 300:
                        _cleanup_uploads(uploads, bot_token)
                        return jsonify({"success": False, "error": f"Cloud upload failed ({uploaded.status_code})."}), 502
                discord_payload["attachments"] = [{"id": str(i), "filename": name,
                                                    "uploaded_filename": by_id[str(i)]["upload_filename"]}
                                                   for i, (_, name, _) in enumerate(file_info)]
            except Exception:
                _cleanup_uploads(uploads, bot_token)
                return jsonify({"success": False, "error": "Cloud upload failed or timed out."}), 502

    try:
        if use_multipart:
            resp = _send_small_multipart(channel_id, bot_token, discord_payload, file_info)
        else:
            resp = _req.post(
                f"https://discord.com/api/v10/channels/{channel_id}/messages",
                headers={"Authorization": f"Bot {bot_token}", "Content-Type": "application/json"},
                json=discord_payload, timeout=15, allow_redirects=False)
    except _MultipartRequestTooLarge:
        # The body was measured before contacting Create Message.
        return jsonify({"success": False, "error": "Multipart request exceeds Discord's 25 MiB request limit."}), 413
    except Exception:
        # Message creation may have succeeded. Never switch send method here.
        return jsonify({"success": False, "uncertain": True, "error": "Discord's response was not received. The message may have been sent; retry unchanged with the same nonce."}), 502

    if 400 <= resp.status_code < 500 and resp.status_code != 408:
        _cleanup_uploads(uploads, bot_token)
    if 300 <= resp.status_code < 400 or resp.status_code == 408 or resp.status_code >= 500:
        return jsonify({"success": False, "uncertain": True, "error": f"Discord service error ({resp.status_code}); the message may have been sent. Retry unchanged with the same nonce."}), 502

    if resp.status_code not in (200, 201):
        if resp.status_code == 403:
            if dest_meta.get("is_thread") and dest_meta.get("locked"):
                return jsonify({"success": False, "error": "Permission denied (403): this thread is locked and Nero lacks the Manage Threads permission needed to post in it. Unlock the thread or grant Nero Manage Threads, then retry."}), 403
            if dest_meta.get("is_thread"):
                return jsonify({"success": False, "error": f"Permission denied (403): Nero cannot post in this thread ({channel_id}). It may be a private thread Nero has not joined, or Nero lacks Send Messages in Threads here."}), 403
            return jsonify({"success": False, "error": f"Permission denied (403): Nero lacks permissions in channel {channel_id}"}), 403
        elif resp.status_code == 404:
            if dest_meta.get("is_thread"):
                return jsonify({"success": False, "error": f"Thread not found (404): thread {channel_id} does not exist or Nero cannot access it. It may have been deleted."}), 404
            return jsonify({"success": False, "error": f"Channel not found (404): Channel {channel_id} does not exist or bot cannot access it"}), 404
        elif resp.status_code == 429:
            retry_after = None
            if hasattr(resp, "headers") and hasattr(resp.headers, "get"):
                raw_ra = resp.headers.get("Retry-After")
                if isinstance(raw_ra, (str, int, float)) and re.fullmatch(r"\d{1,6}(?:\.\d{1,3})?", str(raw_ra)):
                    retry_after = str(raw_ra)
            if not retry_after:
                try:
                    j = resp.json()
                    if isinstance(j, dict) and re.fullmatch(r"\d{1,6}(?:\.\d{1,3})?", str(j.get("retry_after", ""))):
                        retry_after = str(j["retry_after"])
                except Exception:
                    pass
            msg = f"Discord rate limit reached (429). Please retry after {retry_after}s." if retry_after else "Discord rate limit reached (429). Please wait a moment before trying again."
            res_dict = {"success": False, "error": msg}
            if retry_after:
                res_dict["retry_after"] = retry_after
            return jsonify(res_dict), 429
        return jsonify({"success": False, "error": f"Discord API error {resp.status_code}."}), 400

    try:
        message_result = resp.json()
        msg_id = message_result.get("id")
    except Exception:
        msg_id = None
    if not msg_id or not str(msg_id).isdigit():
        return jsonify({"success": False, "uncertain": True, "error": "Discord did not confirm a message ID; the message may have been sent. Retry unchanged with the same nonce."}), 502
    # Only delete a retry's newly uploaded files if Discord explicitly returned
    # cloud filenames for every attachment. Ordinary Message objects often omit
    # these; their CDN URLs are not proof of cloud-upload identity.
    returned = message_result.get("attachments")
    if uploads and isinstance(returned, list) and returned and all(
            isinstance(a, dict) and isinstance(a.get("uploaded_filename"), str)
            and a["uploaded_filename"] for a in returned):
        used = {a["uploaded_filename"] for a in returned}
        _cleanup_uploads([u for u in uploads if u["upload_filename"] not in used], bot_token)
    msg_snowflake = int(msg_id) if msg_id and str(msg_id).isdigit() else None

    has_rr = bool(buttons or select_menus)
    has_action_menus = bool(normalized_action_menus)

    # If interactive components were included and Discord created/returned the message, persist records
    if (has_rr or has_action_menus) and msg_id:
        action_kv_key = action_menu_msg_kv_key(int(msg_id))

        # Check whether this message pre-existed the current HTTP request attempt
        async def check_prior_state():
            async with aiosqlite.connect(DB_PATH) as db:
                has_panel = False
                if has_rr:
                    c1 = await db.execute("SELECT 1 FROM reaction_role_panels WHERE message_id = ?", (int(msg_id),))
                    has_panel = (await c1.fetchone()) is not None

                has_action_binding = False
                if has_action_menus:
                    c_act = await db.execute(
                        "SELECT 1 FROM guild_settings_kv WHERE guild_id = ? AND key = ?",
                        (guild_id, action_kv_key),
                    )
                    has_action_binding = (await c_act.fetchone()) is not None

                has_nonce = False
                if nonce:
                    c2 = await db.execute("SELECT 1 FROM embed_send_nonces WHERE nonce = ? AND guild_id = ?", (str(nonce)[:25], guild_id))
                    has_nonce = (await c2.fetchone()) is not None
                return has_panel or has_action_binding, has_nonce

        try:
            prior_panel_existed, prior_nonce_existed = run_async(check_prior_state())
        except Exception:
            prior_panel_existed, prior_nonce_existed = False, False

        # Snowflake creation timestamp check: if Discord snowflake was created > 2 seconds prior to request start,
        # it was created by an earlier attempt and returned due to nonce deduplication.
        prior_snowflake_timestamp = False
        if nonce and msg_snowflake and msg_snowflake > (1 << 40):
            msg_created_ts = ((msg_snowflake >> 22) + 1420070400000) / 1000.0
            if msg_created_ts < req_start_ts - 2.0:
                prior_snowflake_timestamp = True

        is_preexisting = prior_panel_existed or prior_nonce_existed or prior_snowflake_timestamp

        # Record nonce mapping in database so subsequent retries identify pre-existence
        if nonce:
            async def record_nonce():
                async with aiosqlite.connect(DB_PATH) as db:
                    await db.execute("""
                        INSERT OR REPLACE INTO embed_send_nonces (nonce, guild_id, channel_id, message_id, created_at)
                        VALUES (?, ?, ?, ?, ?)
                    """, (str(nonce)[:25], guild_id, int(channel_id), int(msg_id), time.time()))
                    await db.commit()
            try:
                run_async(record_nonce())
            except Exception:
                pass

        async def persist_interactive_components():
            async with aiosqlite.connect(DB_PATH) as db:
                if has_rr:
                    await db.execute("""
                        INSERT OR REPLACE INTO reaction_role_panels
                        (message_id, guild_id, exclusive, max_roles, require_confirmation)
                        VALUES (?, ?, ?, ?, ?)
                    """, (int(msg_id), guild_id, int(bool(panel_config.get("exclusive"))),
                          int(panel_config.get("max_roles", 0)),
                          int(bool(panel_config.get("require_confirmation")))))

                    # Clean up any existing records for this message_id to ensure idempotency on retries
                    await db.execute("DELETE FROM reaction_role_select_options WHERE message_id = ?", (int(msg_id),))
                    await db.execute("DELETE FROM reaction_role_selects WHERE message_id = ?", (int(msg_id),))
                    await db.execute("DELETE FROM reaction_roles WHERE message_id = ?", (int(msg_id),))
                    await db.execute("DELETE FROM reaction_role_expiry WHERE message_id = ? AND user_id = 0", (int(msg_id),))

                    # Persist buttons
                    for chunk_idx, i in enumerate(range(0, min(len(buttons), 25), 5)):
                        chunk = buttons[i:i+5]
                        for b_idx, btn in enumerate(chunk):
                            raw_role = str(btn.get("role_id") or btn.get("role") or "").strip()
                            if not raw_role.isdigit():
                                continue
                            b_role = int(raw_role)
                            b_label = str(btn.get("label") or "").strip()
                            b_emoji = str(btn.get("emoji") or "").strip() or None
                            b_color = str(btn.get("color") or "blurple").lower()
                            b_booster = int(bool(btn.get("booster_only")))
                            raw_req = btn.get("required_role_id")
                            b_req = int(str(raw_req).strip()) if raw_req and str(raw_req).strip().isdigit() else None
                            b_expiry = int(btn.get("expiry_days", 0))
                            b_custom_id = f"rr_{b_role}_{msg_id}_{chunk_idx}_{b_idx}"

                            await db.execute("""
                                INSERT INTO reaction_roles
                                (guild_id, channel_id, message_id, button_label, button_emoji,
                                 button_color, role_id, booster_only, required_role_id,
                                 row_index, button_index, custom_id)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, (guild_id, int(channel_id), int(msg_id), b_label, b_emoji,
                                  b_color, b_role, b_booster, b_req, chunk_idx, b_idx, b_custom_id))

                            if b_expiry > 0:
                                expires_str = (datetime.now(timezone.utc) + timedelta(days=b_expiry)).isoformat()
                                await db.execute("""
                                    INSERT OR REPLACE INTO reaction_role_expiry
                                    (guild_id, user_id, role_id, message_id, expires_at)
                                    VALUES (?, 0, ?, ?, ?)
                                """, (guild_id, b_role, int(msg_id), expires_str))

                    # Persist role select menus
                    btn_rows = (len(buttons) + 4) // 5 if buttons else 0
                    for s_idx, sm in enumerate(select_menus):
                        row_idx = btn_rows + s_idx
                        s_custom_id = f"rr_sel_{msg_id}_{row_idx}"
                        s_placeholder = str(sm.get("placeholder") or "Select a role...").strip()[:150]
                        cursor = await db.execute("""
                            INSERT INTO reaction_role_selects
                            (guild_id, channel_id, message_id, row_index, custom_id, placeholder, min_values, max_values)
                            VALUES (?, ?, ?, ?, ?, ?, 1, 1)
                        """, (guild_id, int(channel_id), int(msg_id), row_idx, s_custom_id, s_placeholder))
                        select_id = cursor.lastrowid

                        for opt_pos, opt in enumerate(sm.get("options") or []):
                            raw_role = str(opt.get("role_id") or opt.get("value") or "").strip()
                            if not raw_role.isdigit():
                                continue
                            opt_role = int(raw_role)
                            opt_label = str(opt.get("label") or "Role Option").strip()[:100]
                            opt_desc = str(opt.get("description") or "").strip()[:100] or None
                            opt_emoji = str(opt.get("emoji") or "").strip() or None
                            opt_booster = int(bool(opt.get("booster_only")))
                            raw_req = opt.get("required_role_id")
                            opt_req = int(str(raw_req).strip()) if raw_req and str(raw_req).strip().isdigit() else None
                            opt_expiry = int(opt.get("expiry_days", 0))

                            await db.execute("""
                                INSERT INTO reaction_role_select_options
                                (select_id, message_id, role_id, label, description, emoji, booster_only, required_role_id, expiry_days, position)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, (select_id, int(msg_id), opt_role, opt_label, opt_desc, opt_emoji, opt_booster, opt_req, opt_expiry, opt_pos))

                            if opt_expiry > 0:
                                expires_str = (datetime.now(timezone.utc) + timedelta(days=opt_expiry)).isoformat()
                                await db.execute("""
                                    INSERT OR REPLACE INTO reaction_role_expiry
                                    (guild_id, user_id, role_id, message_id, expires_at)
                                    VALUES (?, 0, ?, ?, ?)
                                """, (guild_id, opt_role, int(msg_id), expires_str))

                    # Also insert into rr_panels for dashboard backwards compatibility
                    panel_title = (embeds[0].get("title") if embeds else None) or content[:50] or "Interactive Panel"
                    panel_desc = (embeds[0].get("description") if embeds else None) or content or ""
                    panel_color = (f"#{embeds[0].get('color'):06x}" if embeds and embeds[0].get("color") else "#7c5cbf")
                    all_buttons_repr = list(buttons)
                    for sm in select_menus:
                        for opt in sm.get("options", []):
                            all_buttons_repr.append({
                                "label": opt.get("label", "Role"),
                                "role_id": opt.get("role_id"),
                                "color": "blurple",
                                "emoji": opt.get("emoji")
                            })
                    await db.execute("""
                        INSERT INTO rr_panels
                            (guild_id, title, description, color, channel_id, buttons,
                             exclusive, max_roles, require_confirmation, required_role)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        guild_id, panel_title, panel_desc, panel_color, str(channel_id),
                        json.dumps(all_buttons_repr), int(bool(panel_config.get("exclusive"))),
                        int(panel_config.get("max_roles", 0)),
                        int(bool(panel_config.get("require_confirmation"))), ""
                    ))

                # Persist Action Select Menu binding into guild_settings_kv (completely separate from reaction roles)
                if has_action_menus:
                    binding_record = build_published_binding_record(
                        guild_id=guild_id,
                        channel_id=int(channel_id),
                        message_id=int(msg_id),
                        normalized_menus=normalized_action_menus,
                    )
                    await db.execute("""
                        INSERT INTO guild_settings_kv (guild_id, key, value, updated_at)
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(guild_id, key) DO UPDATE
                        SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                    """, (guild_id, action_kv_key, json.dumps(binding_record)))

                await db.commit()

        try:
            run_async(persist_interactive_components())
        except Exception:
            kind_label = "reaction role" if has_rr else "action menu"
            if is_preexisting:
                # Retry scenario: Discord returned an existing message (via nonce deduplication or pre-existing SQLite record).
                # Transaction rollback preserves previously committed records; DO NOT delete existing Discord message.
                return jsonify({
                    "success": False,
                    "error": f"Failed to refresh {kind_label} persistence on retry. Prior configuration was preserved.",
                    "message_id": str(msg_id)
                }), 500

            # First-attempt orphan scenario: message was newly minted on Discord but never successfully persisted in SQLite.
            delete_ok = False
            try:
                del_resp = _req.delete(
                    f"https://discord.com/api/v10/channels/{channel_id}/messages/{msg_id}",
                    headers={"Authorization": f"Bot {bot_token}"},
                    timeout=5,
                )
                if del_resp.status_code in (200, 204, 404):
                    delete_ok = True
            except Exception:
                delete_ok = False

            if delete_ok:
                return jsonify({
                    "success": False,
                    "error": f"Failed to persist {kind_label} configuration. Message was rolled back."
                }), 500
            else:
                return jsonify({
                    "success": False,
                    "error": f"Failed to persist {kind_label}s and compensation deletion failed. Orphan message {msg_id} remains in channel {channel_id} — please delete manually.",
                    "orphan_message_id": str(msg_id),
                    "channel_id": str(channel_id)
                }), 500

        async def _rollback_persisted_components():
            async with aiosqlite.connect(DB_PATH) as db:
                if has_rr:
                    await db.execute("DELETE FROM reaction_role_select_options WHERE message_id = ?", (int(msg_id),))
                    await db.execute("DELETE FROM reaction_role_selects WHERE message_id = ?", (int(msg_id),))
                    await db.execute("DELETE FROM reaction_roles WHERE message_id = ?", (int(msg_id),))
                    await db.execute("DELETE FROM reaction_role_panels WHERE message_id = ?", (int(msg_id),))
                if has_action_menus and not is_preexisting:
                    await db.execute(
                        "DELETE FROM guild_settings_kv WHERE guild_id = ? AND key = ?",
                        (guild_id, action_kv_key),
                    )
                await db.commit()

        # Patch message on Discord with deterministic custom_ids
        try:
            patched_rows = []
            for r_idx, chunk in enumerate(discord_payload.get("components", [])):
                new_row = {"type": 1, "components": []}
                for b_idx, c in enumerate(chunk.get("components", [])):
                    new_comp = dict(c)
                    if c.get("type") == 2:
                        if c.get("style") == 5:
                            # Link buttons keep url and have no custom_id
                            pass
                        elif "custom_id" in c:
                            c_role = c["custom_id"].split("_")[1]
                            new_comp["custom_id"] = f"rr_{c_role}_{msg_id}_{r_idx}_{b_idx}"
                    elif c.get("type") == 3:
                        if str(c.get("custom_id") or "").startswith(ACTION_SELECT_CUSTOM_ID_PREFIX):
                            new_comp["custom_id"] = build_action_select_custom_id(msg_id, r_idx)
                        else:
                            new_comp["custom_id"] = f"rr_sel_{msg_id}_{r_idx}"
                    new_row["components"].append(new_comp)
                patched_rows.append(new_row)

            patch_resp = _req.patch(
                f"https://discord.com/api/v10/channels/{channel_id}/messages/{msg_id}",
                headers={"Authorization": f"Bot {bot_token}", "Content-Type": "application/json"},
                json={"components": patched_rows},
                timeout=10,
            )
            if patch_resp.status_code >= 400:
                # Discord rejected component update. Rollback SQLite records to prevent desynchronization
                try:
                    run_async(_rollback_persisted_components())
                except Exception:
                    pass

                if not is_preexisting:
                    try:
                        _req.delete(
                            f"https://discord.com/api/v10/channels/{channel_id}/messages/{msg_id}",
                            headers={"Authorization": f"Bot {bot_token}"},
                            timeout=5,
                        )
                    except Exception:
                        pass

                return jsonify({
                    "success": False,
                    "error": f"Failed to configure interactive components on Discord (API error {patch_resp.status_code}). Configuration was not applied."
                }), 502
        except Exception:
            try:
                run_async(_rollback_persisted_components())
            except Exception:
                pass
            if not is_preexisting:
                try:
                    _req.delete(
                        f"https://discord.com/api/v10/channels/{channel_id}/messages/{msg_id}",
                        headers={"Authorization": f"Bot {bot_token}"},
                        timeout=5,
                    )
                except Exception:
                    pass
            return jsonify({
                "success": False,
                "error": "Failed to communicate with Discord to configure interactive components."
            }), 502

    log_action(guild_id, f"Sent embed builder message to channel {channel_id}", "embedbuilder")
    return jsonify({"success": True, "message_id": msg_id,
                    "destination_type": "thread" if dest_meta.get("is_thread") else "channel",
                    "thread_unarchived": bool(thread_unarchived),
                    "auto_archive_extended": bool(dest_meta.get("auto_archive_extended"))})


# ── Action Sets CRUD (guild-scoped, stored in guild_settings_kv) ────────

@api_bp.route("/embedbuilder/action-sets", methods=["GET"])
@require_api_permission(LEVEL_OWNER)
def api_embedbuilder_list_action_sets():
    guild_id = get_session_guild_id()

    async def fetch():
        sets = await list_action_sets(guild_id)
        usage = await get_action_set_usage_map(guild_id)
        for s in sets:
            refs = usage.get(s["id"], [])
            s["in_use_count"] = len(refs)
            s["referencing_message_ids"] = refs
        return sets

    return jsonify({"success": True, "action_sets": run_async(fetch())})


@api_bp.route("/embedbuilder/action-sets/<set_id>", methods=["GET"])
@require_api_permission(LEVEL_OWNER)
def api_embedbuilder_get_action_set(set_id: str):
    guild_id = get_session_guild_id()

    async def fetch():
        item = await get_action_set(guild_id, set_id)
        if not item:
            return None
        usage = await get_action_set_usage_map(guild_id)
        refs = usage.get(item["id"], [])
        item["in_use_count"] = len(refs)
        item["referencing_message_ids"] = refs
        return item

    action_set = run_async(fetch())
    if not action_set:
        return jsonify({"success": False, "error": "Action Set not found in this server."}), 404
    return jsonify({"success": True, "action_set": action_set})


@api_bp.route("/embedbuilder/action-sets", methods=["POST"])
@require_api_permission(LEVEL_OWNER)
def api_embedbuilder_create_action_set():
    guild_id = get_session_guild_id()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "Invalid JSON body."}), 400

    record, err = run_async(create_action_set(guild_id, data))
    if err or not record:
        return jsonify({"success": False, "error": err or "Failed to create Action Set."}), 400

    record["in_use_count"] = 0
    record["referencing_message_ids"] = []
    log_action(guild_id, f"Created Action Set '{record['name']}' ({record['id']})", "embedbuilder")
    return jsonify({"success": True, "action_set": record}), 201


@api_bp.route("/embedbuilder/action-sets/<set_id>", methods=["PUT"])
@require_api_permission(LEVEL_OWNER)
def api_embedbuilder_update_action_set(set_id: str):
    guild_id = get_session_guild_id()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "Invalid JSON body."}), 400

    record, err, status = run_async(update_action_set(guild_id, set_id, data))
    if err or not record:
        return jsonify({"success": False, "error": err or "Failed to update Action Set."}), status

    usage = run_async(get_action_set_usage_map(guild_id))
    refs = usage.get(record["id"], [])
    record["in_use_count"] = len(refs)
    record["referencing_message_ids"] = refs
    log_action(guild_id, f"Updated Action Set '{record['name']}' ({record['id']})", "embedbuilder")
    return jsonify({"success": True, "action_set": record}), 200


@api_bp.route("/embedbuilder/action-sets/<set_id>", methods=["DELETE"])
@require_api_permission(LEVEL_OWNER)
def api_embedbuilder_delete_action_set(set_id: str):
    guild_id = get_session_guild_id()
    body = request.get_json(silent=True) or {}
    force = (
        str(request.args.get("force", "")).strip().lower() in ("1", "true", "yes")
        or (isinstance(body, dict) and body.get("force") is True)
    )

    ok, result, status = run_async(delete_action_set(guild_id, set_id, force=force))
    if not ok:
        return jsonify(result), status

    log_action(
        guild_id,
        f"Deleted Action Set '{set_id}'" + (" (forced while in use)" if result.get("was_in_use") else ""),
        "embedbuilder",
    )
    return jsonify(result), 200


# ── Templates (whole message: content + all embeds + buttons + selects + action menus) ──
#
# ONE route, TWO editors. The old page (`manage/embedbuilder.html`) and the new
# block editor both post here, so the rule is:
#
#   * no marker  -> the old editor's contract, unchanged: the document is built
#                   here from a fixed key list, action menus go through the
#                   server's normalisation, and nothing the caller invents is
#                   stored. This is byte-for-byte what `main` writes; a
#                   differential test pins it (tests/test_embedbuilder_old_editor_diff.py).
#   * `X-Nero-Editor: 1` -> the new editor's contract: same normalisation, plus
#                   keys preserved from the row this save REPLACES. Preserved
#                   keys never come from the request: a caller cannot inject a
#                   field the row did not already have, and `guild_id` is never
#                   accepted from either side.
#
# See docs/nero-editor/08-template-save-contract.md for the two contracts side
# by side and why the marker exists.
NERO_EDITOR_MARKER_HEADER = "X-Nero-Editor"

# Keys the route builds itself. A stored row can never add them back, because
# the builder already decided what they are.
_TEMPLATE_OWNED_KEYS = {
    "name", "flat", "content", "embeds", "buttons", "select_menus",
    "panel_config", "action_select_menus", "action_sets",
}
# Never preserved from anywhere: a template is stored per guild and must not
# carry one.
_TEMPLATE_NEVER_PRESERVED = {"guild_id"}


def _is_new_editor_request() -> bool:
    """Whether this request comes from the new block editor, explicitly."""
    return (request.headers.get(NERO_EDITOR_MARKER_HEADER) or "").strip() == "1"


def _template_doc_from_request(guild_id: str, data: dict):
    """Build the stored document exactly as `main` does.

    Returns ``(doc, error_response)``; ``error_response`` is not None when the
    request must be refused, and is returned to the caller untouched.
    """
    embeds = data.get("embeds") or []
    ok, err = _validate_embeds(embeds)
    if not ok:
        return None, jsonify({"success": False, "error": err})
    err = _footer_errors(embeds, None)
    if err:
        return None, (jsonify({"success": False, "error": err}), 400)

    buttons = data.get("buttons") or []
    select_menus = data.get("select_menus") or []
    action_select_menus = data.get("action_select_menus") or []
    raw_inline_sets = data.get("action_sets")

    if not isinstance(buttons, list) or not isinstance(select_menus, list) or not isinstance(action_select_menus, list):
        return None, (jsonify({"success": False, "error": "Component fields must be lists"}), 400)

    clean_action_menus = []
    snapshot_action_sets = []
    if action_select_menus:
        inline_sets_map, inline_err = sanitize_template_action_sets(raw_inline_sets)
        if inline_err or inline_sets_map is None:
            return None, (jsonify({"success": False, "error": inline_err or "Invalid action_sets in template"}), 400)

        guild_sets_list = run_async(list_action_sets(guild_id))
        guild_sets_map = {
            s["id"]: {"id": s["id"], "name": s["name"], "actions": s["actions"]}
            for s in guild_sets_list
        }

        btn_rows = (len(buttons) + 4) // 5 if buttons else 0
        role_sel_rows = len(select_menus)
        norm_menus, menu_err = validate_action_select_menus(
            action_select_menus,
            guild_action_sets=guild_sets_map,
            starting_row_index=btn_rows + role_sel_rows,
            require_existing_action_sets=False,
            inline_action_sets=inline_sets_map,
        )
        if menu_err or norm_menus is None:
            return None, (jsonify({"success": False, "error": menu_err or "Invalid Action Select Menus"}), 400)

        clean_action_menus = strip_internal_menu_fields(norm_menus)
        # Snapshot ONLY the Action Sets referenced by this template (guild-owned preferred, no guild_id embedded)
        referenced_ids = []
        seen_ids = set()
        for m in clean_action_menus:
            for opt in m["options"]:
                as_id = opt["action_set_id"]
                if as_id not in seen_ids:
                    seen_ids.add(as_id)
                    referenced_ids.append(as_id)
        for as_id in referenced_ids:
            src = guild_sets_map.get(as_id) or inline_sets_map.get(as_id)
            if src:
                snapshot_action_sets.append({
                    "id": src["id"],
                    "name": src["name"],
                    "actions": src["actions"],
                })

    doc = {
        "content": data.get("content") or "",
        "embeds": embeds,
        "buttons": buttons,
        "select_menus": select_menus,
        "panel_config": data.get("panel_config") or {},
    }
    if clean_action_menus:
        doc["action_select_menus"] = clean_action_menus
        doc["action_sets"] = snapshot_action_sets

    return doc, None


def _stored_template_doc(guild_id: str, name: str) -> dict:
    """The row this save replaces, as stored; ``{}`` when there is none."""
    async def read():
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute(
                "SELECT data FROM embed_templates WHERE guild_id = ? AND name = ?",
                (guild_id, name),
            ) as cursor:
                row = await cursor.fetchone()
        return row[0] if row else None

    raw = run_async(read())
    if not raw:
        return {}
    try:
        stored = json.loads(raw)
    except Exception:
        return {}
    return stored if isinstance(stored, dict) else {}


def _merge_preserved_keys(doc: dict, stored: dict) -> dict:
    """Add back what the stored row had and this save does not produce.

    The builder's values always win: only keys the row had and the document
    does not are copied over, so a preserved key can never overwrite a
    normalised one (ids, row indices, limits, trimmed strings).
    """
    if not isinstance(stored, dict):
        return doc

    flat_stored = "embeds" not in stored and "content" not in stored
    if flat_stored:
        # A bare-embed row keeps its extras inside the bare embed.
        if isinstance(doc.get("embeds"), list) and len(doc["embeds"]) == 1 \
                and isinstance(doc["embeds"][0], dict):
            embed = doc["embeds"][0]
            for key, value in stored.items():
                if key in _TEMPLATE_OWNED_KEYS or key in _TEMPLATE_NEVER_PRESERVED:
                    continue
                if key.startswith("_") or key in embed:
                    continue
                embed[key] = value
        return doc

    for key, value in stored.items():
        if key in _TEMPLATE_OWNED_KEYS or key in _TEMPLATE_NEVER_PRESERVED:
            continue
        if key.startswith("_") or key in doc:
            continue
        doc[key] = value

    if isinstance(doc.get("action_select_menus"), list):
        doc["action_select_menus"] = _merge_preserved_menus(
            doc["action_select_menus"], stored.get("action_select_menus"))
        if isinstance(doc.get("action_sets"), list):
            doc["action_sets"] = _merge_preserved_action_sets(
                doc["action_sets"], stored.get("action_sets"))
    return doc


def _merge_preserved_menus(menus: list, stored_menus) -> list:
    stored_list = stored_menus if isinstance(stored_menus, list) else []
    by_id = {}
    for entry in stored_list:
        if isinstance(entry, dict) and entry.get("id"):
            by_id[str(entry["id"])] = entry

    merged = []
    for index, menu in enumerate(menus):
        if not isinstance(menu, dict):
            merged.append(menu)
            continue
        previous = by_id.get(str(menu.get("id")))
        if previous is None and index < len(stored_list) and isinstance(stored_list[index], dict):
            previous = stored_list[index]
        item = dict(menu)
        if previous:
            for key, value in previous.items():
                if key == "options" or key.startswith("_") or key in item:
                    continue
                item[key] = value
            previous_opts = previous.get("options")
            if isinstance(previous_opts, list) and isinstance(item.get("options"), list):
                by_value = {}
                for opt in previous_opts:
                    if isinstance(opt, dict) and "value" in opt:
                        by_value[str(opt["value"])] = opt
                options = []
                for opt_index, opt in enumerate(item["options"]):
                    if not isinstance(opt, dict):
                        options.append(opt)
                        continue
                    old_opt = by_value.get(str(opt.get("value")))
                    if old_opt is None and opt_index < len(previous_opts) \
                            and isinstance(previous_opts[opt_index], dict):
                        old_opt = previous_opts[opt_index]
                    option = dict(opt)
                    if old_opt:
                        for key, value in old_opt.items():
                            if key.startswith("_") or key in option:
                                continue
                            option[key] = value
                    options.append(option)
                item["options"] = options
        merged.append(item)
    return merged


def _merge_preserved_action_sets(sets: list, stored_sets) -> list:
    stored_list = stored_sets if isinstance(stored_sets, list) else []
    by_id = {}
    for entry in stored_list:
        if isinstance(entry, dict) and entry.get("id"):
            by_id[str(entry["id"])] = entry

    merged = []
    for entry in sets:
        if not isinstance(entry, dict):
            merged.append(entry)
            continue
        previous = by_id.get(str(entry.get("id")))
        item = {key: value for key, value in entry.items()}
        item.pop("guild_id", None)
        if previous:
            previous_actions = previous.get("actions")
            actions = item.get("actions")
            if isinstance(previous_actions, list) and isinstance(actions, list):
                patched = []
                for index, action in enumerate(actions):
                    if not isinstance(action, dict):
                        patched.append(action)
                        continue
                    old_action = previous_actions[index] \
                        if index < len(previous_actions) and isinstance(previous_actions[index], dict) else {}
                    action_out = dict(action)
                    for key, value in old_action.items():
                        if key.startswith("_") or key in action_out:
                            continue
                        action_out[key] = value
                    patched.append(action_out)
                item["actions"] = patched
        merged.append(item)
    return merged


def _write_template_row(guild_id: str, name: str, doc: dict) -> None:
    async def save():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT OR REPLACE INTO embed_templates (guild_id, name, data)
                VALUES (?, ?, ?)
            """, (guild_id, name, json.dumps(doc)))
            await db.commit()

    run_async(save())


@api_bp.route("/embedbuilder/template/save", methods=["POST"])
@require_api_permission(LEVEL_OWNER)
def api_embedbuilder_save_template():
    guild_id = get_session_guild_id()
    data = request.json or {}
    name = (data.get("name") or "").strip().lower()
    if not name:
        return jsonify({"success": False, "error": "Template name required"})

    if _is_new_editor_request():
        return _save_template_for_new_editor(guild_id, name, data)

    doc, error = _template_doc_from_request(guild_id, data)
    if error is not None:
        return error

    _write_template_row(guild_id, name, doc)
    log_action(guild_id, f"Saved embed builder template '{name}'", "embedbuilder")
    return jsonify({"success": True})


def _save_template_for_new_editor(guild_id: str, name: str, data: dict):
    """The new editor's save: the same document, plus what the row already had.

    `flat` keeps a bare-embed row bare (very old /embed_create rows) instead of
    turning it into a document on the first save.
    """
    flat_in = bool(data.get("flat"))
    request_body = data
    if flat_in and not isinstance(data.get("embeds"), list):
        # A bare embed arrives as top-level keys, the shape old rows are in.
        bare = {key: value for key, value in data.items()
                if key not in STRUCTURAL_KEYS and key not in _TEMPLATE_NEVER_PRESERVED
                and not str(key).startswith("_")}
        request_body = dict(data)
        request_body["embeds"] = [bare]

    doc, error = _template_doc_from_request(guild_id, request_body)
    if error is not None:
        return error

    stored = _stored_template_doc(guild_id, name)
    doc = _merge_preserved_keys(doc, stored)
    doc.pop("guild_id", None)

    if flat_in and isinstance(doc.get("embeds"), list) and len(doc["embeds"]) == 1 \
            and not doc["content"] and not doc["buttons"] and not doc["select_menus"] \
            and not doc.get("action_select_menus") and not doc.get("action_sets"):
        doc = doc["embeds"][0]

    _write_template_row(guild_id, name, doc)
    log_action(guild_id, f"Saved embed builder template '{name}'", "embedbuilder")
    return jsonify({"success": True})


@api_bp.route("/embedbuilder/templates", methods=["GET"])
@require_api_permission(LEVEL_OWNER)
def api_embedbuilder_list_templates():
    guild_id = get_session_guild_id()

    async def fetch():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT name FROM embed_templates WHERE guild_id = ? ORDER BY name ASC",
                (guild_id,))
            return [r[0] for r in await cursor.fetchall()]

    return jsonify({"templates": run_async(fetch())})


@api_bp.route("/embedbuilder/template/<name>", methods=["GET"])
@require_api_permission(LEVEL_OWNER)
def api_embedbuilder_get_template(name: str):
    guild_id = get_session_guild_id()

    async def fetch():
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT data FROM embed_templates WHERE guild_id = ? AND name = ?",
                (guild_id, name.lower()))
            row = await cursor.fetchone()
            return row[0] if row else None

    raw = run_async(fetch())
    if not raw:
        return jsonify({"template": None})

    try:
        doc = json.loads(raw)
    except Exception:
        return jsonify({"template": None})

    # Legacy rows: data was a single embed dict, no "embeds"/"content" keys.
    # `legacy_shape` and `raw` travel with the document so the editor knows
    # exactly which JSON to write back (and can compare before overwriting).
    # `raw` is the row exactly as stored, so it needs its own copy: the
    # sanitising below mutates the view in place.
    stored = json.loads(raw)
    shape = "wrapped"
    if isinstance(doc, dict) and "embeds" not in doc and "content" not in doc:
        doc = {"content": "", "embeds": [doc]}
        shape = "flat"

    # Sanitize any embedded action_sets to guarantee no foreign guild_id leaks
    if isinstance(doc, dict) and "action_sets" in doc:
        clean_sets, err = sanitize_template_action_sets(doc.get("action_sets"))
        if not err and clean_sets is not None:
            doc["action_sets"] = list(clean_sets.values())
        else:
            doc["action_sets"] = []

    return jsonify({"template": doc, "legacy_shape": shape, "raw": stored})


@api_bp.route("/embedbuilder/template/<name>", methods=["DELETE"])
@require_api_permission(LEVEL_OWNER)
def api_embedbuilder_delete_template(name: str):
    guild_id = get_session_guild_id()

    async def delete():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM embed_templates WHERE guild_id = ? AND name = ?",
                (guild_id, name.lower()))
            await db.commit()

    run_async(delete())
    log_action(guild_id, f"Deleted embed builder template '{name}'", "embedbuilder")
    return jsonify({"success": True})


# ═══════════════════════════════════════════════════════════════════════
# APPLICATION EMOJIS — the "isn't available to the bot" fallback
#
# Bot's own guild emoji and other-servers emoji (both handled by the
# /api/guild/emojis* routes in core.py) are used directly when they
# already work. This covers the remaining case: an emoji from ANYWHERE
# (including servers the bot has never joined) pasted as its raw ID or
# <:name:id>/<a:name:id> markdown. Discord's CDN serves emoji images
# publicly by ID with no auth required, so downloading doesn't need the
# bot to share a guild with the source — only UPLOADING it as an
# Application Emoji (which the bot's own token owns, usable everywhere,
# no USE_EXTERNAL_EMOJIS needed) does.
# ═══════════════════════════════════════════════════════════════════════

MAX_APP_EMOJI_BYTES = 256 * 1024
_VALID_NAME_RE = re.compile(r"[^a-zA-Z0-9_]")


# The raw-ID / <:name:id> / <a:name:id> parser used to live here. It moved
# to utils/emoji.py so the Economy currency fields can accept exactly the
# same formats without a second implementation; this alias keeps every
# existing call site working unchanged.
_parse_emoji_input = parse_emoji_input


def _sanitize_emoji_name(name: str) -> str:
    cleaned = _VALID_NAME_RE.sub("_", name or "emoji").strip("_") or "emoji"
    if len(cleaned) < 2:
        cleaned = (cleaned + "_emoji")
    return cleaned[:32]


def _downscale_static_image(data: bytes) -> bytes | None:
    """Iteratively shrinks a static image until it fits Discord's 256KiB
    application-emoji cap. Returns None if it still doesn't fit after the
    smallest attempted size — the caller treats that as an import failure
    rather than uploading something Discord will just reject anyway."""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        img = Image.open(io.BytesIO(data)).convert("RGBA")
    except Exception:
        return None
    for scale in (0.75, 0.5, 0.35, 0.25, 0.15):
        w, h = img.size
        resized = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="PNG")
        candidate = buf.getvalue()
        if len(candidate) <= MAX_APP_EMOJI_BYTES:
            return candidate
    return None


def _upload_application_emoji(bot_token: str, app_id: str, name: str,
                               image_bytes: bytes, content_type: str) -> dict:
    data_uri = f"data:{content_type};base64,{base64.b64encode(image_bytes).decode()}"
    for attempt_name in (name, f"{name}_{os.urandom(2).hex()}"):
        resp = _req.post(
            f"https://discord.com/api/v10/applications/{app_id}/emojis",
            headers={"Authorization": f"Bot {bot_token}", "Content-Type": "application/json"},
            json={"name": attempt_name, "image": data_uri},
            timeout=20,
        )
        if resp.status_code in (200, 201):
            return {"ok": True, "data": resp.json()}
        try:
            detail = resp.json()
        except Exception:
            detail = {"message": resp.text}
        # A name collision is the only failure worth a single silent
        # retry (with a randomized suffix) — every other failure (image
        # invalid, 2000-emoji cap reached, rate limited) is real and
        # should surface to the person importing, not get retried blind.
        if "name" in json.dumps(detail).lower() and attempt_name == name:
            continue
        return {"ok": False, "error": detail.get("message", str(detail))}
    return {"ok": False, "error": "Could not resolve a unique emoji name"}


@api_bp.route("/app-emojis", methods=["GET"])
@require_api_permission(LEVEL_OWNER)
def api_list_app_emojis():
    async def fetch():
        await app_emoji_cache.ensure_table()
        return await app_emoji_cache.list_all()

    return jsonify({"results": run_async(fetch())})


@api_bp.route("/app-emojis/import", methods=["POST"])
@require_api_permission(LEVEL_OWNER)
def api_import_app_emoji():
    guild_id = get_session_guild_id()
    data = request.json or {}
    parsed = _parse_emoji_input(data.get("raw") or "")
    if not parsed:
        return jsonify({"success": False,
                        "error": "Paste an emoji ID or its <:name:id> / <a:name:id> markdown"})
    source_id, source_name, animated = parsed

    bot_token = os.getenv("DISCORD_TOKEN", "")
    app_id = os.getenv("DISCORD_CLIENT_ID", "")
    if not bot_token or not app_id:
        return jsonify({"success": False, "error": "Bot credentials not configured"})

    async def do_import():
        await app_emoji_cache.ensure_table()
        cached = await app_emoji_cache.get_by_source(source_id)
        if cached:
            return {"success": True, "cached": True, **cached}

        cdn_url = f"https://cdn.discordapp.com/emojis/{source_id}.{'gif' if animated else 'png'}"
        try:
            img_resp = _req.get(cdn_url, timeout=15)
        except Exception as e:
            return {"success": False, "error": f"Could not reach Discord's CDN: {e}"}
        if img_resp.status_code != 200:
            return {"success": False, "error": "That emoji ID doesn't resolve to a real image on Discord's CDN"}

        image_bytes = img_resp.content
        content_type = img_resp.headers.get("Content-Type", "image/gif" if animated else "image/png")

        if len(image_bytes) > MAX_APP_EMOJI_BYTES:
            if animated:
                return {"success": False,
                        "error": ("This animated emoji is over Discord's 256KiB application-emoji "
                                  "limit and can't be auto-downscaled yet — try a smaller source, "
                                  "or import it manually from the Developer Portal.")}
            resized = _downscale_static_image(image_bytes)
            if not resized:
                return {"success": False,
                        "error": "This emoji is too large to fit under Discord's 256KiB limit even after downscaling"}
            image_bytes = resized
            content_type = "image/png"

        clean_name = _sanitize_emoji_name(source_name)
        result = _upload_application_emoji(bot_token, app_id, clean_name, image_bytes, content_type)
        if not result["ok"]:
            return {"success": False, "error": f"Discord rejected the import: {result['error']}"}

        emoji_obj = result["data"]
        await app_emoji_cache.save_mapping(
            source_id, source_name, animated, emoji_obj["id"], emoji_obj["name"])
        return {"success": True, "cached": False,
                "id": emoji_obj["id"], "name": emoji_obj["name"], "animated": animated}

    result = run_async(do_import())
    if result.get("success"):
        log_action(guild_id, f"Imported application emoji '{result.get('name')}'", "embedbuilder")
    return jsonify(result)

