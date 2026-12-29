"""Capture what `main` stores for a set of old-editor template-save bodies.

Run INSIDE a worktree of `main`, from that worktree's root:

    git worktree add --detach /tmp/mainwt main
    cd /tmp/mainwt
    python /home/user/Nilive-Bot/scripts/capture_embedbuilder_rows.py \
        | sed -n '/^{/,$p' > tests/fixtures/embedbuilder_rows_from_main.json

(Re-capture only when intentionally re-baselining against a new `main`; the
fixture is the old editor's contract, not this branch's.)

The output is the fixture `tests/test_embedbuilder_old_editor_diff.py` compares
this branch against: for every body, the exact text `main` put in
`embed_templates.data`.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.getcwd())
os.environ["DASHBOARD_TESTING"] = "1"
os.environ["OWNER_ID"] = "999999999"

from scripts.phase1_support import GUILD, USER, reset_database, rows, execute  # noqa: E402
import asyncio  # noqa: E402

BODIES = {
    "plain": {
        "name": "Shot Plain",
        "content": "Pick a role",
        "embeds": [{"title": "Roles", "color": 0x7C5CBF,
                    "footer": {"text": "Nero"}, "custom_border": "glow"}],
        "buttons": [],
        "select_menus": [],
        "action_select_menus": [],
        "action_sets": [],
        "panel_config": {"exclusive": 0, "max_roles": 0, "require_confirmation": False},
    },
    "buttons": {
        "name": "Shot Buttons",
        "content": "",
        "embeds": [],
        "buttons": [
            {"label": "Gamer", "role_id": "2002", "color": "green", "emoji": "<:gg:123456789012345678>"},
            {"label": "  Member  ", "role_id": "2001", "color": "blurple", "emoji": ""},
        ],
        "select_menus": [],
        "action_select_menus": [],
        "action_sets": [],
        "panel_config": {"exclusive": 1, "max_roles": 2, "require_confirmation": True},
    },
    "role_selects": {
        "name": "Shot Selects",
        "content": "",
        "embeds": [],
        "buttons": [],
        "select_menus": [{
            "placeholder": "  Pick your roles  ",
            "min_values": 1,
            "max_values": 3,
            "options": [
                {"label": " Gamer ", "value": "2002", "description": "  green  ", "emoji": ""},
                {"label": "Member", "value": "2001"},
            ],
        }],
        "action_select_menus": [],
        "action_sets": [],
        "panel_config": {"exclusive": 0, "max_roles": 3, "require_confirmation": False},
    },
    "action_menus": {
        "name": "Shot Menus",
        "content": "",
        "embeds": [],
        "buttons": [{"label": "Gamer", "role_id": "2002", "color": "green"}],
        "select_menus": [],
        "action_select_menus": [{
            "id": "act_next",
            "placeholder": "  What next?  ",
            "min_values": 1,
            "max_values": 2,
            "row_index": 0,
            "keep_me": "yes",
            "options": [
                {"value": "  help  ", "label": "  Help  ", "action_set_id": "set_help",
                 "emoji": "", "option_note": "keep"},
                {"value": "rules", "label": "Rules", "action_set_id": "set_rules",
                 "description": " read the rules "},
            ],
        }],
        "action_sets": [
            {"id": "set_help", "name": " Help ", "guild_id": 7, "actions": [
                {"type": "send_message", "message": "Here to help.", "public": True,
                 "allow_role_mentions": False, "colour": "blurple", "action_note": "keep"}]},
            {"id": "set_rules", "name": "Rules", "actions": [
                {"type": "send_message", "message": "Read them.", "public": False}]},
        ],
        "panel_config": {"exclusive": 0, "max_roles": 0, "require_confirmation": False},
    },
    "flat_row": {
        "name": "Shot Flat",
        "title": "Welcome",
        "description": "Read the rules.",
        "color": "blurple",
        "author": "Nero",
        "footer": "Nero • 2026",
        "image": "https://cdn.example/big.png",
        "url": "https://example.com/welcome",
        "odd_key": {"a": 1},
    },
    "foreign_keys": {
        "name": "Shot Foreign",
        "content": "x",
        "embeds": [],
        "buttons": [],
        "select_menus": [],
        "action_select_menus": [],
        "action_sets": [],
        "panel_config": {},
        "guild_id": 42,
        "schema_version": 9,
        "row_owner_note": "do not lose me",
        "future_field": {"nested": [1, 2, 3]},
    },
}


async def main():
    await reset_database()
    execute("INSERT OR REPLACE INTO dashboard_users (guild_id, user_id, permission_level, enabled) "
            "VALUES (?, ?, 'owner', 1)", (GUILD, USER))
    import dashboard.app as dash
    dash.app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
    client = dash.app.test_client()
    with client.session_transaction() as session:
        session["user"] = {"id": str(USER), "username": "Capture"}
        session["guild_id"] = GUILD
        session["expires_at"] = time.time() + 7200
        session["csrf_token"] = "capture-csrf"

    out = {}
    for key, body in BODIES.items():
        response = client.post("/api/embedbuilder/template/save", json=body,
                               headers={"X-CSRF-Token": "capture-csrf"})
        name = body["name"].strip().lower()
        stored = rows("SELECT data FROM embed_templates WHERE name = ?", (name,))
        out[key] = {
            "name": name,
            "body": body,
            "status": response.status_code,
            "response": response.get_json(),
            "stored": stored[0][0] if stored else None,
        }
    print(json.dumps(out, indent=2, ensure_ascii=False, sort_keys=True))


asyncio.run(main())
