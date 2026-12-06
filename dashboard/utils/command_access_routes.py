"""Group-first endpoints. Every step runs under server auth + a SQLite reservation."""

from __future__ import annotations
from datetime import datetime, timezone
import time
from functools import wraps
from flask import jsonify, request
from dashboard.utils import command_access_service as svc
from dashboard.utils import discord_command_permissions as discord_api
from utils.command_catalog import read_runtime_catalog


def register(app, ns):
    auth = ns["require_api_permission"](ns["LEVEL_OWNER"])

    def live_authority(handler):
        @wraps(handler)
        def checked(*args, **kwargs):
            guild = ns["get_session_guild_id"]()
            actor = ns["current_user_id"]()
            if not guild or not actor:
                return jsonify(success=False, error="No authenticated guild context."), 403
            try:
                discord_api.require_live_command_management_authority(guild, actor)
            except (discord_api.CommandAccessValidationError, discord_api.DiscordCommandApiError) as exc:
                return ns["_json_discord_cmd_error"](exc)
            return handler(*args, **kwargs)
        return checked

    def context(write=False):
        guild = ns["get_session_guild_id"]()
        actor = ns["current_user_id"]()
        if not guild or not actor:
            raise svc.AccessConflict("No authenticated guild context.")
        if write and request.headers.get("X-Guild-ID") != str(guild):
            raise svc.AccessConflict("Guild changed. Reload before saving.")
        return int(guild), str(actor)

    def snapshot(guild, fresh=False):
        response = app.make_response(ns["_command_access_payload"](force_refresh=fresh))
        if response.status_code != 200:
            return None, response
        payload = response.get_json()
        state = svc.load_state(ns["DB_PATH"], guild)
        rows = svc.policy_rows(ns["DB_PATH"], guild)
        runtime = read_runtime_catalog(ns["DB_PATH"])
        payload["commands"] = svc.describe(state, payload["commands"], runtime, rows)
        payload["group_state"] = state
        payload["runtime_available"] = runtime is not None
        return (payload, rows), None

    def failure(exc):
        return (
            jsonify(success=False, code="command_access_conflict", error=str(exc)),
            409,
        )

    @app.route("/api/commands/groups", methods=["GET"])
    @ns["rate_limit"](60, 60)
    @auth
    @live_authority
    def groups_read():
        try:
            guild, _ = context()
            result, error = snapshot(guild, request.args.get("refresh") == "1")
            return error if error is not None else jsonify(result[0])
        except svc.AccessConflict as exc:
            return failure(exc)

    @app.route("/api/commands/groups/preview", methods=["POST"])
    @ns["rate_limit"](30, 60)
    @auth
    @live_authority
    def groups_preview():
        try:
            guild, actor = context(True)
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                raise svc.AccessConflict("JSON object required.")
            result, error = snapshot(guild, True)
            if error is not None:
                return error
            payload, rows = result
            state = payload["group_state"]
            if data.get("revision") != state["revision"]:
                raise svc.AccessConflict("Settings changed. Refresh before previewing.")
            policy = None
            if data.get("action") != "inherit" and not (
                data.get("action") == "group" and data.get("mode") == "default"
            ):
                mode, roles = discord_api.validate_policy_request(
                    guild, data.get("mode"), data.get("role_ids")
                )
                policy = {"mode": mode, "role_ids": roles}
            operation = svc.plan(
                state,
                payload["commands"],
                rows,
                data.get("action"),
                data.get("group"),
                data.get("names"),
                policy,
                actor,
            )
            # Preview is persisted without changing the desired group or any grants.
            with svc.writer(ns["DB_PATH"], guild):
                current = svc.load_state(ns["DB_PATH"], guild)
                if current["revision"] != state["revision"]:
                    raise svc.AccessConflict("Settings changed while previewing.")
                active = current.get("operation")
                if active and active["status"] not in (
                    "preview",
                    "synced",
                    "cancelled",
                ):
                    raise svc.AccessConflict(
                        "Resume or cancel the current operation first."
                    )
                current["operation"] = operation
                svc.save_state(ns["DB_PATH"], guild, current, current["revision"])
            return jsonify(
                success=True,
                guild_id=str(guild),
                operation=operation,
                revision=current["revision"],
            )
        except (svc.AccessConflict, discord_api.CommandAccessValidationError) as exc:
            return failure(exc)

    @app.route("/api/commands/groups/step", methods=["POST"])
    @ns["rate_limit"](120, 60)
    @auth
    @live_authority
    def groups_step():
        try:
            guild, actor = context(True)
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                raise svc.AccessConflict("JSON object required.")
            with svc.writer(ns["DB_PATH"], guild):
                state = svc.load_state(ns["DB_PATH"], guild)
                op = state.get("operation")
                if (
                    not op
                    or op["id"] != data.get("operation_id")
                    or op["actor"] != actor
                ):
                    raise svc.AccessConflict(
                        "Operation does not belong to this user and guild."
                    )
                if data.get("revision") != state["revision"]:
                    raise svc.AccessConflict("Operation changed. Refresh its progress.")
                if data.get("cancel") is True:
                    if op["status"] == "preview":
                        op["status"] = "cancelled"
                    else:
                        # Applied grants remain applied. No misleading whole-batch rollback.
                        op["status"] = "cancelled"
                    svc.save_state(ns["DB_PATH"], guild, state, state["revision"])
                    return jsonify(
                        success=True,
                        operation=op,
                        revision=state["revision"],
                        groups=state["groups"],
                        guild_id=str(guild),
                    )
                if op["status"] == "cancelled":
                    raise svc.AccessConflict("Operation was cancelled.")
                if time.time() < op.get("next_at", 0):
                    return (
                        jsonify(
                            success=False,
                            operation=op,
                            revision=state["revision"],
                            groups=state["groups"],
                            guild_id=str(guild),
                            retry_after=op["next_at"] - time.time(),
                        ),
                        429,
                    )
                if op["status"] == "preview":
                    if data.get("apply") is not True:
                        raise svc.AccessConflict("Explicit Apply is required.")
                    if op["action"] == "group":
                        if op["policy"] is None:
                            state["groups"].pop(op["group"], None)
                        else:
                            state["groups"][op["group"]] = {
                                **op["policy"],
                                "version": op["id"],
                            }
                    op["status"] = "pending"
                    svc.save_state(ns["DB_PATH"], guild, state, state["revision"])
                if data.get("retry") is True:
                    for item in op["items"]:
                        if item["status"] in (
                            "failed",
                            "indeterminate",
                            "needs_authorization",
                        ):
                            item["status"] = "pending"
                item = next(
                    (i for i in op["items"] if i["status"] in ("pending", "applying")),
                    None,
                )
                if item is not None:
                    # Re-read registry, overrides, policies and runtime before ANY resend.
                    result, error = snapshot(guild, True)
                    if error is not None:
                        if error.status_code == 429:
                            retry = max(
                                1, float((error.get_json() or {}).get("retry_after", 1))
                            )
                            op["next_at"] = time.time() + retry
                            svc.save_state(
                                ns["DB_PATH"], guild, state, state["revision"]
                            )
                            return (
                                jsonify(
                                    success=False,
                                    operation=op,
                                    revision=state["revision"],
                                    guild_id=str(guild),
                                    retry_after=retry,
                                ),
                                429,
                            )
                        return error
                    payload, rows = result
                    svc.reconcile_completed(op, payload["commands"], rows, guild)
                    command = next(
                        (
                            c
                            for c in payload["commands"]
                            if c["command_name"] == item["name"]
                        ),
                        None,
                    )
                    current = rows.get(item["name"])
                    own_commit = bool(
                        current
                        and item.get("stamp")
                        and current[0] == item["command_id"]
                        and current[3] == int(actor)
                        and current[4] == item["stamp"]
                    )
                    native_commit = (
                        item.get("stamp") and item["target"] is None and current is None
                    )
                    if (
                        not command
                        or not command["configurable"]
                        or command["discord_command_id"] != item["command_id"]
                    ):
                        item.update(
                            status="conflict",
                            error="Runtime classification or command identity changed.",
                        )
                    elif svc.unexpected_remote_change(item, command, guild):
                        item.update(
                            status="conflict",
                            error="Discord permissions changed since preview. No newer override was replaced; review and re-preview.",
                        )
                    elif (
                        current != item["baseline"]
                        and not own_commit
                        and not native_commit
                    ):
                        item.update(
                            status="conflict",
                            error="A newer individual policy exists. Re-preview; it was not overwritten.",
                        )
                    else:
                        item["status"] = "applying"
                        item.setdefault("stamp", datetime.now(timezone.utc).isoformat())
                        # Confirmation is scoped to the live override fingerprint, never a blind batch boolean.
                        fingerprint = sorted(
                            discord_api.normalize_permission_tuples(
                                command["discord_overrides"]
                            )
                            or []
                        )
                        if data.get("confirm_command") == item["name"] and data.get(
                            "confirm_overrides"
                        ) == [list(x) for x in fingerprint]:
                            item["confirmed_overrides"] = fingerprint
                        svc.save_state(ns["DB_PATH"], guild, state, state["revision"])
                        target = item["target"] or {
                            "mode": "administrators",
                            "role_ids": [],
                        }
                        response = app.make_response(
                            ns["_apply_command_access"](
                                item["name"],
                                {
                                    **target,
                                    "confirm_replace": item.get("confirmed_overrides")
                                    == fingerprint,
                                },
                                reset_default=item["target"] is None,
                                saved_at_override=item["stamp"],
                                expected_overrides=command["discord_overrides"],
                                expected_policy_marker=[current],
                            )
                        )
                        body = response.get_json() or {}
                        if response.status_code == 200:
                            svc.complete_item(ns["DB_PATH"], guild, state, item)
                            item["result"] = body
                        else:
                            status = (
                                "needs_authorization"
                                if response.status_code == 401
                                or body.get("code", "").startswith("oauth_")
                                else (
                                    "indeterminate"
                                    if body.get("partial_failure")
                                    or body.get("code")
                                    in (
                                        "discord_network_error",
                                        "discord_verification_mismatch",
                                    )
                                    else "failed"
                                )
                            )
                            item.update(
                                status=status,
                                error=body.get("error", "Update failed"),
                                code=body.get("code"),
                            )
                            if body.get("code") == "confirm_replace_required":
                                item["confirmation_overrides"] = fingerprint
                            if response.status_code == 429:
                                op["next_at"] = time.time() + max(
                                    1, float(body.get("retry_after", 1))
                                )
                            if status == "needs_authorization":
                                # Stop the batch, not just this item.
                                for pending in op["items"]:
                                    if pending["status"] == "pending":
                                        pending["status"] = "needs_authorization"
                    op["next_at"] = max(op.get("next_at", 0), time.time() + 1)
                op["status"] = svc.operation_status(op)
                svc.save_state(ns["DB_PATH"], guild, state, state["revision"])
                return jsonify(
                    success=op["status"] == "synced",
                    guild_id=str(guild),
                    operation=op,
                    revision=state["revision"],
                    groups=state["groups"],
                )
        except (svc.AccessConflict, discord_api.CommandAccessValidationError) as exc:
            return failure(exc)
