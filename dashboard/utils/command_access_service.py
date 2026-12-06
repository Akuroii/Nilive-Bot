"""Group access state and cross-process write coordination. No Discord credentials persisted.

Bot authorization continues to read command_access_policies only. KV holds desired
configuration/provenance and a resumable journal, NOT an alternative runtime grant.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import sqlite3
import time
import uuid

from utils.command_catalog import COMMAND_GROUP, process_identity

STATE_KEY = "command_access.groups.v1"
LOCK_KEY = "command_access.writer.v1"


class AccessConflict(Exception):
    pass


@contextmanager
def connect(path):
    db = sqlite3.connect(path, timeout=5)
    try:
        db.execute("PRAGMA busy_timeout=5000")
        with db:
            yield db
    finally:
        db.close()


def get_value(db, guild, key, default=None):
    row = db.execute(
        "SELECT value FROM guild_settings_kv WHERE guild_id=? AND key=?", (guild, key)
    ).fetchone()
    return json.loads(row[0]) if row else default


def put_value(db, guild, key, value):
    db.execute(
        "INSERT INTO guild_settings_kv(guild_id,key,value) VALUES(?,?,?) ON CONFLICT(guild_id,key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP",
        (guild, key, json.dumps(value, separators=(",", ":"))),
    )


def load_state(path, guild):
    with connect(path) as db:
        return get_value(
            db,
            guild,
            STATE_KEY,
            {"revision": 0, "groups": {}, "inherited": {}, "operation": None},
        )


def save_state(path, guild, state, expected):
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        current = get_value(db, guild, STATE_KEY, {"revision": 0})
        if current["revision"] != expected:
            raise AccessConflict("Policies changed elsewhere. Refresh before retrying.")
        state["revision"] = expected + 1
        put_value(db, guild, STATE_KEY, state)


@contextmanager
def writer(path, guild, command=None):
    """SQLite reservation, never a SQLite transaction across network I/O.

    No time-based takeover of a live writer. Dead-process takeover is delayed
    beyond the upstream request timeout; the journal forces live reconciliation
    before resending an interrupted item. PID birth prevents PID reuse mistakes.
    """
    token = uuid.uuid4().hex
    key = LOCK_KEY + (":" + command if command else "")
    deadline = time.monotonic() + 5
    while True:
        blocked = False
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            locks = db.execute(
                "SELECT key,value FROM guild_settings_kv WHERE guild_id=? AND (key=? OR key LIKE ?)",
                (guild, LOCK_KEY, LOCK_KEY + ":%"),
            ).fetchall()
            for existing_key, raw in locks:
                if command and existing_key not in (LOCK_KEY, key):
                    continue
                previous = json.loads(raw)
                live = process_identity(previous["pid"]) == previous.get("birth")
                if live or time.time() - previous["at"] < 60:
                    blocked = True
                    break
            if not blocked:
                put_value(
                    db,
                    guild,
                    key,
                    {
                        "token": token,
                        "pid": os.getpid(),
                        "birth": process_identity(),
                        "at": time.time(),
                    },
                )
        if not blocked:
            break
        if time.monotonic() >= deadline:
            raise AccessConflict(
                "Another command access write is in progress. Retry later."
            )
        time.sleep(0.025)
    try:
        yield token
    finally:
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            current = get_value(db, guild, key)
            if current and current["token"] == token:
                db.execute(
                    "DELETE FROM guild_settings_kv WHERE guild_id=? AND key=?",
                    (guild, key),
                )


def policy_rows(path, guild):
    with connect(path) as db:
        rows = db.execute(
            "SELECT command_name,discord_command_id,access_mode,role_ids_json,updated_by,updated_at FROM command_access_policies WHERE guild_id=?",
            (guild,),
        ).fetchall()
    return {r[0]: list(r[1:]) for r in rows}


def is_inherited(state, name, row):
    marker = state["inherited"].get(name)
    return bool(
        marker
        and marker.get("row") == row
        and marker.get("group") == COMMAND_GROUP.get(name)
    )


def describe(state, commands, runtime, rows):
    result = []
    for cmd in commands:
        cmd = dict(cmd)
        name = cmd["command_name"]
        live = runtime.get(name) if runtime else None
        group = COMMAND_GROUP.get(name) if live else None
        classified = bool(group and live.get("group") == group)
        cmd["group"] = group or "Unclassified / unavailable"
        cmd["runtime_verified"] = classified
        cmd["configurable"] = bool(cmd["configurable"] and classified)
        row = rows.get(name)
        inherited = is_inherited(state, name, row)
        cmd["source"] = (
            "exception"
            if row and not inherited
            else ("inherited" if state["groups"].get(group) else "default")
        )
        policy = state["groups"].get(group)
        if inherited and not policy and row:
            cmd["sync_status"] = "pending_default_sync"
        if cmd["source"] == "inherited" and policy:
            if (
                not inherited
                or state["inherited"][name].get("version") != policy["version"]
            ):
                cmd["sync_status"] = "pending_group_sync"
        result.append(cmd)
    return result


def plan(state, commands, rows, action, group, names, policy, actor):
    """Pure preview. Existing rows without exact provenance remain exceptions."""
    if action not in ("group", "exception", "inherit"):
        raise AccessConflict("Invalid operation.")
    available = {c["command_name"]: c for c in commands}
    if action == "group":
        selected = [c for c in commands if c["group"] == group]
        if not selected:
            raise AccessConflict("Group has no verified registered slash commands.")
    else:
        if (
            not isinstance(names, list)
            or not names
            or any(not isinstance(n, str) for n in names)
            or len(names) != len(set(names))
            or len(names) > 100
        ):
            raise AccessConflict("Select valid commands.")
        if any(n not in available or available[n]["group"] != group for n in names):
            raise AccessConflict("Command is not in this group.")
        selected = [available[n] for n in names]
    items = []
    counts = {"affected": 0, "matching": 0, "exceptions": 0, "locked": 0}
    for c in selected:
        name = c["command_name"]
        row = rows.get(name)
        if not c["configurable"]:
            counts["locked"] += 1
            continue
        if action == "group" and row and not is_inherited(state, name, row):
            counts["exceptions"] += 1
            continue
        target = policy if action != "inherit" else state["groups"].get(group)
        # None explicitly means remove command overrides AND local policy,
        # restoring native defaults, not writing an equivalent admin policy.
        target = (
            {"mode": target["mode"], "role_ids": target["role_ids"]} if target else None
        )
        matching = (
            row is None and target is None and not c["discord_overrides"]
        ) or bool(
            target
            and row
            and row[1] == target["mode"]
            and roles_match(row[2], target["role_ids"])
            and c["sync_status"] == "in_sync"
        )
        counts["matching" if matching else "affected"] += 1
        items.append(
            {
                "name": name,
                "command_id": c["discord_command_id"],
                "baseline": row,
                "remote_baseline": c["discord_overrides"],
                "target": target,
                "status": "pending",
                "confirm_replace": False,
            }
        )
    return {
        "id": uuid.uuid4().hex,
        "actor": str(actor),
        "action": action,
        "group": group,
        "policy": policy,
        "base_revision": state["revision"],
        "items": items,
        "counts": counts,
        "status": "preview",
        "next_at": 0,
    }


def complete_item(path, guild, state, item):
    """Called only after verified Discord + local save. Provenance is journaled.

    A crash before this commit leaves the item applying; resume re-reads the
    confirmed row and Discord before adopting it. It never blindly resends.
    """
    row = policy_rows(path, guild).get(item["name"])
    if state["operation"]["action"] == "exception":
        state["inherited"].pop(item["name"], None)
    elif row:
        group = state["operation"]["group"]
        state["inherited"][item["name"]] = {
            "group": group,
            "version": state["groups"].get(group, {}).get("version"),
            "row": row,
        }
    else:
        state["inherited"].pop(item["name"], None)
    item["confirmed_row"] = row
    item["status"] = "synced"
    item.pop("error", None)


def operation_status(operation):
    statuses = [i["status"] for i in operation["items"]]
    if all(s == "synced" for s in statuses):
        return "synced"
    if any(
        s in ("failed", "conflict", "indeterminate", "needs_authorization")
        for s in statuses
    ):
        return "partial_failure"
    return "pending"


def forget_inheritance(path, guild, name):
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        state = get_value(db, guild, STATE_KEY)
        if state is not None:
            state["inherited"].pop(name, None)
            state["revision"] += 1
            put_value(db, guild, STATE_KEY, state)


def roles_match(raw, desired):
    try:
        return json.loads(raw) == desired
    except (TypeError, ValueError):
        return False


def reconcile_completed(operation, commands, rows, guild):
    """A prior success is historical, not proof of sync after a resumed batch."""
    from dashboard.utils.discord_command_permissions import (
        build_discord_permissions_list,
        normalize_permission_tuples,
    )

    by_name = {c["command_name"]: c for c in commands}
    for item in operation["items"]:
        if item["status"] != "synced":
            continue
        command = by_name.get(item["name"])
        target = item["target"]
        expected = (
            build_discord_permissions_list(guild, target["mode"], target["role_ids"])
            if target
            else []
        )
        if (
            not command
            or not command["configurable"]
            or command["discord_command_id"] != item["command_id"]
            or rows.get(item["name"]) != item.get("confirmed_row")
            or normalize_permission_tuples(command["discord_overrides"])
            != normalize_permission_tuples(expected)
        ):
            item.update(
                status="conflict",
                error="A previously confirmed item changed. It was not overwritten; review and re-preview.",
            )


def unexpected_remote_change(item, command, guild):
    """Only reconcile the preview baseline or our intended result, not a third state."""
    from dashboard.utils.discord_command_permissions import (
        build_discord_permissions_list,
        normalize_permission_tuples,
    )

    if command is None:
        return False  # identity check reports this separately
    target = item["target"]
    desired = (
        build_discord_permissions_list(guild, target["mode"], target["role_ids"])
        if target
        else []
    )
    actual = normalize_permission_tuples(command["discord_overrides"])
    baseline = normalize_permission_tuples(item["remote_baseline"])
    expected = normalize_permission_tuples(desired)
    return (
        actual is None
        or baseline is None
        or (actual != baseline and actual != expected)
    )
