#!/usr/bin/env python3
"""Browser verification of the Message Editor against the real Flask routes.

Temp database, test session, Discord's REST API faked. Nothing leaves the
machine. Usage: CHROMIUM_EXECUTABLE=/path python scripts/verify_message_editor_browser.py
"""
import asyncio, json, os, sys, threading, time
from contextlib import contextmanager
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(DASHBOARD_TESTING="1", DASHBOARD_FORCE_HTTP="1", OWNER_ID="999999999")
from scripts.phase1_support import GUILD, USER, reset_database, execute  # noqa: E402
import requests  # noqa: E402

asyncio.run(reset_database())
os.environ["DISCORD_TOKEN"] = "fake-token"
ROLE, CHANNEL, BOT, BOTROLE = "300000000000000003", "555555555555555555", "111111111111111111", "222222222222222222"
SENT = []
FAIL_SEND = [False]
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360000000020001e221bc330000000049454e44ae426082")


class Resp:
    def __init__(self, code, data):
        self.status_code, self._data, self.headers, self.text = code, data, {}, json.dumps(data)
        self.content, self.ok = self.text.encode(), code < 400

    def json(self):
        return self._data


def fake(method, url, **kw):
    path = url.split("/api/v10", 1)[-1].split("?")[0]
    roles = [{"id": str(GUILD), "name": "@everyone", "position": 0, "permissions": "0"},
             {"id": ROLE, "name": "Gamer", "position": 1, "permissions": "0", "color": 0x3366ff},
             {"id": BOTROLE, "name": "Nero", "position": 10, "permissions": str(1 << 28), "managed": True}]
    if method == "POST" and path.endswith("/messages"):
        if FAIL_SEND[0]:
            return Resp(403, {"message": "Missing Permissions", "code": 50013})
        SENT.append(kw.get("json") or {"multipart": True})
        return Resp(200, {"id": str(900000000000000000 + len(SENT)), "channel_id": CHANNEL})
    if method in ("PATCH", "DELETE"):
        return Resp(200, {})
    if path == "/users/@me":
        return Resp(200, {"id": BOT})
    if path == f"/guilds/{GUILD}/members/{BOT}":
        return Resp(200, {"user": {"id": BOT}, "roles": [BOTROLE]})
    if path == f"/guilds/{GUILD}/roles":
        return Resp(200, roles)
    if path == f"/guilds/{GUILD}":
        return Resp(200, {"id": str(GUILD), "owner_id": str(USER), "premium_tier": 0, "roles": roles})
    if path == f"/channels/{CHANNEL}":
        return Resp(200, {"id": CHANNEL, "guild_id": str(GUILD), "type": 0, "name": "announcements"})
    return Resp(404, {})


requests.get = lambda url, **kw: fake("GET", url, **kw)
requests.post = lambda url, **kw: fake("POST", url, **kw)
requests.patch = lambda url, **kw: fake("PATCH", url, **kw)
requests.delete = lambda url, **kw: fake("DELETE", url, **kw)
requests.request = lambda method, url, **kw: fake(method.upper(), url, **kw)

from flask import session  # noqa: E402
import dashboard.app as dash  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

execute("INSERT OR REPLACE INTO dashboard_users (guild_id,user_id,permission_level,enabled) VALUES (?,?,'owner',1)", (GUILD, USER))
execute("INSERT OR IGNORE INTO bot_guilds (guild_id,name,owner_id,member_count,synced_at) VALUES (?,'Test',?,3,'2027-01-01')", (GUILD, USER))


@dash.app.before_request
def _session():
    if "user" not in session:
        session.update(user={"id": str(USER), "username": "Tester", "avatar": None},
                       guild_id=GUILD, expires_at=time.time() + 7200, csrf_token="t")


server = make_server("127.0.0.1", 8151, dash.app, threaded=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = "http://127.0.0.1:8151"

from playwright.sync_api import sync_playwright  # noqa: E402

RESULTS = []
STEP_PAGE = [None]


def check(name, ok, detail=""):
    RESULTS.append(ok)
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  [{detail}]"), flush=True)


def stubs(page, hang=False):
    def handle(route):
        url = route.request.url
        if hang and ("/api/guild/roles" in url or "/api/guild/channels" in url):
            return  # never answered
        if "/api/guild/roles" in url:
            return route.fulfill(json={"results": [{"id": ROLE, "name": "Gamer", "text": "Gamer", "color": "#3366ff", "assignable": True}]})
        if "/api/guild/channels" in url:
            return route.fulfill(json={"results": [{"id": CHANNEL, "name": "announcements", "text": "announcements", "type": 0}]})
        if url.endswith("/api/guild/emojis/external"):
            return route.fulfill(json={"servers": [{"guild_name": "Other", "emojis": [{"id": "777777777777777777", "name": "far", "animated": False}]}]})
        if url == BASE + "/api/app-emojis":  # exact: a wrong prefix must reach the server and 404
            return route.fulfill(json={"results": [{"id": "666666666666666666", "name": "appmoji", "animated": False}]})
        if "/api/guild/emojis" in url:
            return route.fulfill(json={"results": []})
        if url.endswith("/api/app-emojis/import"):
            return route.fulfill(json={"success": True, "id": "888888888888888888", "name": "copied", "animated": False})
        if not url.startswith(BASE):
            return route.abort()
        route.continue_()
    page.route("**/*", handle)


def fresh(browser, hang=False):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, bypass_csp=True)
    page = ctx.new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.asked, page.decline = [], False

    def answer(dialog):
        page.asked.append(dialog.message)
        dialog.dismiss() if page.decline else dialog.accept()
    page.on("dialog", answer)
    stubs(page, hang)
    return ctx, page


def editor(page):
    page.goto(BASE + "/embed-builder/preview", wait_until="domcontentloaded")
    page.wait_for_function("window.NeroProto && document.querySelector('[data-page-module]').shadowRoot.querySelector('#save-status').textContent.length > 0", timeout=20000)
    page.wait_for_timeout(500)


def add(page, kind):
    page.click("#add-btn")
    page.click(f"#add-menu [data-type='{kind}']")
    page.wait_for_timeout(200)


def send(page):
    before = len(SENT)
    page.select_option("#target-select", CHANNEL)
    page.wait_for_timeout(150)
    page.click("#send-btn")
    page.wait_for_timeout(1500)
    return SENT[-1] if len(SENT) > before else None


def json_import(page, text, keep=False):
    page.click("#more-btn")
    page.click("#json-btn")
    page.click("#json-tab-import")
    page.fill("#json-input", text)
    page.click("#json-import-btn")
    page.wait_for_timeout(700)
    if not keep:
        page.keyboard.press("Escape")  # unpatched main leaves the dialog open


@contextmanager
def section(name):
    try:
        yield
    except Exception as exc:
        check(name + ": section completed", False, str(exc).splitlines()[0])


def run(browser):
    if os.environ.get("ONLY") == "observe":
        return observe_classic(browser)
    if os.environ.get("ONLY") == "shared":
        return shared_pages(browser)
    with section('editor boot with hanging lookups'):
        ctx, page = fresh(browser, hang=True)
        editor(page)
        page.wait_for_timeout(9000)  # past the 8 s lookup timeout
        add(page, "text")
        check("editor is usable when role/channel lookups never answer",
              page.locator("#blocks textarea").count() > 0, "Add does nothing: boot never finished")
        ctx.close()

    with section('preview, import and role sends'):
        ctx, page = fresh(browser)
        editor(page)
        json_import(page, json.dumps({"content": f"hi <@&{ROLE}> <#{CHANNEL}> <t:1767225600:D> `<t:1>`"}))
        shown = page.inner_text("#preview")
        check("preview shows role and channel names", "@Gamer" in shown and "#announcements" in shown, shown)
        check("preview formats <t:> but not inside code", "2026" in shown and "<t:1767225600" not in shown and "<t:1>" in shown, shown)
        json_import(page, '{"foo":1}')
        check("unrecognised import leaves the draft", "@Gamer" in page.inner_text("#preview"))
        page.keyboard.press("Escape")

        got = send(page)
        check("send: text reaches Discord (mocked)", bool(got) and "hi <@&" in got["content"], got)

        add(page, "role_buttons")
        if page.locator("select[data-path*='roleId']").count() == 0:
            page.click("#blocks .add-btn:visible >> nth=0")
        page.locator("select[data-path*='roleId']:visible").first.select_option(ROLE)
        page.wait_for_timeout(300)
        got = send(page)
        ids = json.dumps((got or {}).get("components"))
        check("send: role button (mocked)", f"rr_{ROLE}" in ids, ids)
        rows = execute_rows("SELECT COUNT(*) FROM sqlite_master WHERE name='reaction_roles'")
        check("send: button role persisted", persisted(ROLE), rows)

        add(page, "role_select")
        if page.locator("select[data-path*='options'][data-path*='roleId']").count() == 0:
            page.click("button:visible:has-text('Add option') >> nth=0")
        page.locator("select[data-path*='options'][data-path*='roleId']:visible").first.select_option(ROLE)
        page.wait_for_timeout(300)
        got = send(page)
        types = [c["type"] for row in (got or {}).get("components", []) for c in row["components"]]
        check("send: role select menu added and sent (mocked)", 3 in types and 2 in types, got)
        check("no page errors (send flows)", not page.errors, page.errors)
        ctx.close()

    with section('portable Action Sets and emoji'):
        # A template carrying an Action Set this server does not have.
        doc = {"content": "menu", "action_select_menus": [{"id": "m1", "placeholder": "Pick", "options": [
            {"id": "o1", "label": "Rules", "value": "rules", "action_set_id": "as_foreign"}]}],
            "action_sets": [{"id": "as_foreign", "name": "Rules", "actions": [{"type": "send_message", "message": "read"}]}]}
        execute("INSERT OR REPLACE INTO embed_templates (guild_id,name,data) VALUES (?,?,?)", (str(GUILD), "portable", json.dumps(doc)))
        ctx, page = fresh(browser)
        editor(page)
        page.click("#more-btn")
        page.click("#templates-btn")
        page.wait_for_selector("#template-select option[value='portable']", state="attached")
        page.select_option("#template-select", "portable")
        page.click("#template-load")
        page.wait_for_timeout(1500)
        page.click("#more-btn")
        page.click("#actionsets-btn")
        page.wait_for_timeout(700)
        check("portable Action Set is offered for import", page.is_visible("#as-import"))
        if page.is_visible("#as-import"):
            page.click("#as-import")
            page.wait_for_timeout(1200)
            check("import creates a server Action Set", not page.is_visible("#as-import") and "Rules" in page.inner_text("#as-list"))
        page.keyboard.press("Escape")
        got = send(page)
        check("send: action menu after import (mocked)", bool(got) and got["components"][0]["components"][0]["type"] == 3, got)

        page.click("#insert-emoji")
        page.wait_for_timeout(500)
        page.click("#emoji-external")
        page.wait_for_timeout(500)
        check("emoji from other servers listed", page.locator("#emoji-grid [data-emoji='<:far:777777777777777777>']").count() == 1)
        page.fill("#emoji-raw", "<:x:999999999999999999>")
        page.click("#emoji-raw-import")
        page.wait_for_timeout(700)
        check("emoji import reports success", "Imported" in page.inner_text("#emoji-status"), page.inner_text("#emoji-status"))
        check("no page errors (template/emoji flows)", not page.errors, page.errors)
        ctx.close()

    with section('Components V2'):
        # Components V2: must say why it cannot send, and send nothing.
        ctx, page = fresh(browser)
        editor(page)
        page.click("#mode-v2")
        page.wait_for_timeout(500)
        before = len(SENT)
        page.click("#send-btn", force=True)
        page.wait_for_timeout(500)
        check("V2 send is refused and nothing leaves", len(SENT) == before and "V2" in (page.get_attribute("#send-btn", "title") or ""))
        ctx.close()

    with section('parity controls'):
        parity(browser)

    with section('parity controls, second set'):
        parity_more(browser)
    with section('stage 1'):
        stage1(browser)
    with section('shared pages'):
        shared_pages(browser)
    with section('Classic editor'):
        # Classic: draws without waiting, and refuses junk JSON.
        ctx, page = fresh(browser, hang=True)
        page.goto(BASE + "/embed-builder", wait_until="domcontentloaded")
        try:
            page.wait_for_selector("#eb-embeds-list > *", timeout=5000)
            drew = True
        except Exception:
            drew = False
        check("Classic draws while lookups hang", drew, page.errors)
        page.click("#eb-json-bridge-btn")
        page.fill("#eb-json-input", '{"foo":1}')
        page.wait_for_timeout(700)
        check("Classic Apply is disabled for unrecognised JSON", page.is_disabled("#eb-json-apply-btn"))
        ctx.close()


def txt(page, sel):
    return page.evaluate("s => { const r = document.querySelector('[data-page-module]').shadowRoot.querySelector(s); return r ? (r.value !== undefined && r.tagName !== 'BUTTON' ? r.value : r.textContent) : null }", sel)


def more(page, item):
    page.click("#more-btn")
    page.click(item)
    page.wait_for_timeout(300)


def open_text(page):
    if not page.locator("#blocks textarea:visible").count():
        page.click("#blocks [data-action='toggle'] >> nth=0")
        page.wait_for_timeout(300)


def close_dialogs(page):
    for _ in range(3):
        page.keyboard.press("Escape")
    page.wait_for_timeout(200)


def step(name, fn):
    page = STEP_PAGE[0]
    try:
        result = fn()
        check(name, bool(result), result)
    except Exception as exc:
        check(name, False, str(exc).splitlines()[0])
        close_dialogs(page)


def parity(browser):
    ctx, page = fresh(browser)
    STEP_PAGE[0] = page
    page.set_default_timeout(6000)
    ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=BASE)
    editor(page)
    preview = lambda: page.inner_text("#preview")

    json_import(page, '{"content":"alpha"}')
    step("P:content-counter shows a length", lambda: (open_text(page), page.locator("#blocks textarea:visible").first.click(), page.wait_for_timeout(300),
                                               "5 / " in page.locator("#blocks [data-counter-for]").first.inner_text())[-1])
    def undo_redo():
        page.click("#undo-btn"); page.wait_for_timeout(300); a = preview()
        page.click("#redo-btn"); page.wait_for_timeout(300)
        return "alpha" not in a and "alpha" in preview()
    step("P:undo and redo", undo_redo)

    for kind in ("user", "role", "channel"):
        def mention(kind=kind):
            open_text(page)
            page.locator("#blocks textarea:visible").first.click()
            page.click("#insert-mention")
            if kind == "user":
                page.fill("#mention-user", "123456789012345678")
            else:
                page.select_option(f"#mention-{kind}", ROLE if kind == "role" else CHANNEL)
            page.click(f"#mention-{kind}-insert")
            page.wait_for_timeout(300)
            value = page.locator("#blocks textarea").first.input_value()
            return {"user": "<@123456789012345678>", "role": f"<@&{ROLE}>", "channel": f"<#{CHANNEL}>"}[kind] in value
        step(f"P:mention insert {kind}", mention)
    page.keyboard.press("Escape")

    step("P:JSON format button", lambda: (more(page, "#json-btn"), page.fill("#json-input", '{"content":"z"}'),
                                          page.click("#json-format-btn"), "\n" in page.input_value("#json-input"))[-1])
    for tab, box in (("studio", "#json-studio-box"), ("discord", "#json-discord-box")):
        def export(tab=tab, box=box):
            page.click(f"#json-tab-{tab}")
            page.click(f"#json-{tab}-copy")
            page.wait_for_timeout(300)
            return "alpha" in page.evaluate("navigator.clipboard.readText()")
        step(f"P:JSON {tab} export copy", export)
    step("P:JSON dialog closes", lambda: (page.keyboard.press("Escape"), not page.is_visible("#json-input"))[-1])
    step("P:invalid JSON reports an error", lambda: (json_import(page, "{nope", keep=True), len(page.inner_text("#json-report")) > 0 and "alpha" in preview())[-1])
    page.keyboard.press("Escape")

    json_import(page, json.dumps({"embeds": [{"title": "T", "footer": {"icon_url": "https://example.com/a.png"}}]}))
    page.wait_for_timeout(300)
    step("P:footer icon without text is refused", lambda: "Footer text is required" in (page.inner_text("#problems") if page.is_visible("#problems") else (page.click("#problems-btn"), page.inner_text("#problems"))[-1]))
    page.keyboard.press("Escape")
    json_import(page, json.dumps({"embeds": [{"title": "Stamp", "timestamp": "2026-03-04T10:00:00Z"}]}))
    step("P:embed timestamp in preview", lambda: "2026" in preview())

    json_import(page, '{"content":"buttons"}')
    add(page, "role_buttons")
    if page.locator("select[data-path*='roleId']").count() == 0:
        page.click("#blocks .add-btn:visible >> nth=0")
    page.locator("select[data-path*='roleId']:visible").first.select_option(ROLE)
    def expiry():
        page.evaluate("document.querySelector('[data-page-module]').shadowRoot.querySelectorAll('#blocks details').forEach(d => d.open = true)")
        box = page.locator("[data-path*='expiryDays']").first
        if not box.is_visible():
            page.click("#blocks :text('Restrictions') >> nth=0")
        box.fill("7")
        page.wait_for_timeout(400)
        got = send(page)
        return got and execute_rows("SELECT 1 FROM reaction_role_expiry")
    step("P:button expiry reaches the database", expiry)
    add(page, "action_menu")
    step("P:action menu block can be added", lambda: (page.click("button:visible:has-text('Add option') >> nth=0"), page.wait_for_timeout(300),
                                                  page.locator("#blocks [data-path*='actionSetId']").count() > 0)[-1])
    step("P:component budget counts", lambda: any(c.isdigit() for c in page.inner_text("#budget")))

    json_import(page, '{"content":"file"}')
    add(page, "attachments")
    def attach():
        page.locator("input[type=file]:not(#json-file)").last.set_input_files({"name": "a.png", "mimeType": "image/png",
            "buffer": bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000" "1f15c4890000000d49444154789c6360000000020001e221bc330000000049454e44ae426082")})
        page.wait_for_timeout(800)
        return "a.png" in page.inner_text("#blocks") and page.locator("#preview img[src^='blob:']").count() > 0
    step("P:attachment added and previewed", attach)
    step("P:attachment send (mocked)", lambda: send(page))
    def embed_attachment():
        add(page, "embed")
        page.locator("#blocks [data-path='[\"image\"]']").first.fill("attachment://a.png")
        page.wait_for_timeout(600)
        return page.locator("#preview .dc-embed img[src^='blob:']").count() == 1
    step("P:embed image from an uploaded file renders", embed_attachment)

    step("P:template save", lambda: (page.click("#save-btn"), page.fill("#save-name-input", "t-new") if page.locator("#save-name-input").count() else page.locator("#save-name-dialog input").first.fill("t-new"),
                                     page.click("#save-name-confirm"), page.wait_for_timeout(1200),
                                     execute_rows("SELECT 1 FROM embed_templates WHERE name='t-new'"))[-1])
    def delete():
        more(page, "#templates-btn")
        page.wait_for_selector("#template-select option[value='t-new']", state="attached")
        page.select_option("#template-select", "t-new")
        page.click("#template-delete"); page.wait_for_timeout(300)
        page.click("#template-delete"); page.wait_for_timeout(1000)
        return not execute_rows("SELECT 1 FROM embed_templates WHERE name='t-new'")
    step("P:template delete", delete)
    page.keyboard.press("Escape")

    def action_set_cancel():
        more(page, "#actionsets-btn")
        page.click("#as-new")
        title = page.inner_text("#as-title")
        page.keyboard.press("Escape")
        return title and not page.is_visible("#as-name")
    step("P:action set dialog title and close", action_set_cancel)
    step("P:reset draft clears", lambda: (more(page, "#reset-draft"), more(page, "#reset-draft"), page.wait_for_timeout(500), "file" not in preview())[-1])
    check("P:no page errors", not page.errors, page.errors)
    ctx.close()

    ctx, page = fresh(browser)
    STEP_PAGE[0] = page
    page.set_viewport_size({"width": 390, "height": 844})
    editor(page)
    step("P:phone tabs switch panes", lambda: (page.click("#tab-preview"), page.wait_for_timeout(300), page.is_visible("#preview"))[-1])
    ctx.close()


def parity_more(browser):
    ctx, page = fresh(browser)
    STEP_PAGE[0] = page
    page.set_default_timeout(6000)
    editor(page)
    field = lambda *path: page.locator("#blocks [data-path='%s']" % json.dumps(list(path), separators=(",", ":"))).first
    json_import(page, '{"content":"panel"}')
    step("P:edit and preview columns are side by side", lambda: page.locator("#preview").bounding_box()["x"] > page.locator("#blocks").bounding_box()["x"] + 200)
    add(page, "role_buttons")
    if not page.locator("#blocks [data-path*='roleId']").count():
        page.click("#blocks .add-btn:visible >> nth=0")
    field("buttons", 0, "roleId").select_option(ROLE)

    def button_settings():
        field("panel", "exclusive").select_option("1")
        field("panel", "maxRoles").fill("2")
        field("panel", "requireConfirmation").check()
        field("buttons", 0, "label").fill("Join")
        field("buttons", 0, "emoji").fill("🎮")
        field("buttons", 0, "style").select_option("success")
        if not field("buttons", 0, "boosterOnly").is_visible():
            page.click("#blocks :text('Restrictions') >> nth=0")
        field("buttons", 0, "boosterOnly").check()
        field("buttons", 0, "requiredRoleId").select_option(ROLE)
        page.wait_for_timeout(500)
        return send(page)
    step("P:button and panel settings send", button_settings)
    mid = lambda: 900000000000000000 + len(SENT)
    step("P:button label, emoji, colour, booster, required role persisted", lambda: execute_rows(
        f"SELECT button_label,button_emoji,button_color,booster_only,required_role_id FROM reaction_roles WHERE message_id={mid()}")
        == [("Join", "🎮", "green", 1, int(ROLE))])
    step("P:panel exclusive, max, confirm persisted", lambda: execute_rows(
        f"SELECT exclusive,max_roles,require_confirmation FROM reaction_role_panels WHERE message_id={mid()}") == [(1, 2, 1)])
    step("P:save status line", lambda: (txt(page, "#save-status") or "").strip())

    def action_sets():
        more(page, "#actionsets-btn")
        page.click("#as-new")
        page.fill("#as-name", "Crud")
        if not page.locator("#as-actions textarea").count():
            page.click("#as-add-action")
        page.locator("#as-actions textarea").first.fill("one")
        page.click("#as-save")
        page.wait_for_timeout(900)
        created = len(execute_rows("SELECT 1 FROM guild_settings_kv WHERE key LIKE 'action_set:%' AND value LIKE '%Crud%'")) == 1
        page.fill("#as-name", "Crud2")
        page.click("#as-save")
        page.wait_for_timeout(900)
        edited = "Crud2" in page.inner_text("#as-list")
        return created and edited
    step("P:action set create and edit", action_sets)

    def action_set_delete():
        row = page.locator("#as-list > *", has_text="Crud2").first
        button = row.locator("[data-as-delete]")
        button.click()
        page.wait_for_timeout(300)
        if button.count():
            button.click()
        page.wait_for_timeout(900)
        return "Crud2" not in page.inner_text("#as-list")
    step("P:action set delete", action_set_delete)
    close_dialogs(page)

    def emoji_search():
        page.click("#insert-emoji")
        page.wait_for_timeout(400)
        total = page.locator("#emoji-grid button").count()
        page.fill("#emoji-search", "fire")
        page.wait_for_timeout(300)
        return 0 < page.locator("#emoji-grid button").count() < total
    step("P:emoji search filters", emoji_search)
    close_dialogs(page)

    def download(tab):
        more(page, "#json-btn")
        page.click(f"#json-tab-{tab}")
        with page.expect_download() as got:
            page.click(f"#json-{tab}-download")
        return got.value.suggested_filename.endswith(".json")
    step("P:JSON studio download", lambda: download("studio"))
    close_dialogs(page)

    def six_rows():
        menu = {"placeholder": "p", "options": [{"label": "a", "role_id": ROLE}]}
        json_import(page, json.dumps({"content": "x", "select_menus": [dict(menu, id=f"s{i}") for i in range(6)]}), keep=True)
        return "action rows" in page.inner_text("#json-report")
    step("P:a sixth action row is reported, not silently dropped", six_rows)
    close_dialogs(page)
    check("P:no page errors (second set)", not page.errors, page.errors)
    ctx.close()


def stage1(browser):
    ctx, page = fresh(browser)
    STEP_PAGE[0] = page
    page.set_default_timeout(6000)

    # Made with the real Classic page, so the draft and storage formats are Classic's own.
    def classic_work():
        page.goto(BASE + "/embed-builder", wait_until="domcontentloaded")
        page.wait_for_selector("#eb-embeds-list > *")
        page.wait_for_timeout(800)
        page.fill("#eb-content", "from classic")
        page.click("#eb-toggle-btn-form")
        page.fill("#eb-btn-label", "OldButton")
        page.select_option("#eb-btn-role", ROLE)
        page.click("#eb-add-btn")
        page.set_input_files("#eb-file-input", {"name": "old.png", "mimeType": "image/png", "buffer": PNG})
        page.click("#eb-emoji-btn")
        page.click("#eb-emoji-scroll .eb-emoji-cell >> nth=3")
        page.wait_for_timeout(1500)
        return page.evaluate("JSON.parse(localStorage.getItem('nero_eb_freq_emoji'))[0].token")
    token = []
    step("S1 setup: Classic draft and frequent emoji saved", lambda: token.append(classic_work()) or True)
    editor(page)

    def classic_draft():
        more(page, "#classic-draft-btn")
        page.wait_for_timeout(1500)
        shown = page.inner_text("#preview")
        kept = page.evaluate("new Promise(r => { const q = indexedDB.open('nero_embedbuilder'); q.onsuccess = () => { const g = q.result.transaction('draft').objectStore('draft').get('composer'); g.onsuccess = () => r(g.result.content); }; })")
        return all(x in shown for x in ("from classic", "OldButton")) and "old.png" in page.inner_text("#blocks") and "from classic" in kept
    step("S1 Classic draft is imported with text, button and file, and left in place", classic_draft)
    def classic_draft_asks():
        close_dialogs(page)
        json_import(page, '{"content":"current work"}')
        page.asked.clear()
        page.decline = True
        try:
            more(page, "#classic-draft-btn")
            page.wait_for_timeout(1200)
        finally:
            page.decline = False
        return len(page.asked) == 1 and "current work" in page.inner_text("#preview")
    step("S1 Classic draft import asks too, and No keeps the draft", classic_draft_asks)
    # The checks below build their own message: they must not depend on the import above.
    close_dialogs(page)
    json_import(page, '{"content":"own message"}')
    add(page, "role_buttons")
    if not page.locator("#blocks [data-path*='roleId']").count():
        page.click("#blocks .add-btn:visible >> nth=0")
    page.locator("select[data-path*='roleId']:visible").first.select_option(ROLE)
    add(page, "attachments")
    page.locator("input[data-file-input-for]").set_input_files({"name": "own.png", "mimeType": "image/png", "buffer": PNG})
    page.wait_for_timeout(700)
    step("S1 phone tab badge counts components", lambda: "1b / 0r / 0a" in page.locator("#tab-preview").text_content())
    step("S1 budget shows action rows and embeds", lambda: all(x in " ".join(page.inner_text("#budget").split()) for x in ("1 / 5 rows", "/ 10 embeds")))
    step("S1 attachment usage counter", lambda: "1 / 10" in page.locator("#blocks [data-attach-usage]").first.text_content().replace("1 of 10", "1 / 10"))

    def browse():
        with page.expect_file_chooser() as chooser:
            page.click("#blocks [data-action='pick-files']")
        chooser.value.set_files({"name": "picked.png", "mimeType": "image/png", "buffer": PNG})
        page.wait_for_timeout(600)
        return "picked.png" in page.inner_text("#blocks")
    step("S1 Choose files adds a file", browse)

    def drop():
        page.locator("#blocks [data-action='pick-files']").evaluate("""(node) => {
            const data = new DataTransfer();
            data.items.add(new File(['x'], 'dropped.txt', { type: 'text/plain' }));
            node.parentElement.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: data }));
        }""")
        page.wait_for_timeout(600)
        return "dropped.txt" in page.inner_text("#blocks")
    step("S1 dropping a file adds it", drop)

    def frequent():
        open_text(page)
        page.locator("#blocks textarea:visible").first.click()
        page.click("#insert-emoji")
        page.wait_for_timeout(600)
        return page.locator("#emoji-grid button").first.get_attribute("data-emoji") == token[0]
    step("S1 Classic's frequently used emoji comes first", frequent)
    step("S1 hovering an emoji shows it enlarged", lambda: (page.hover("#emoji-grid button >> nth=0"),
                                                          page.locator("#emoji-hover .emoji-hover-char, #emoji-hover img").count() == 1)[-1])
    def every_classic_emoji():
        have = set(page.eval_on_selector_all("#emoji-grid [data-emoji]", "n => n.map(b => b.dataset.emoji)"))
        other = ctx.new_page()
        stubs(other)
        other.goto(BASE + "/embed-builder", wait_until="domcontentloaded")
        other.wait_for_selector("#eb-embeds-list > *")
        other.click("#eb-emoji-btn")
        other.wait_for_selector("#eb-emoji-scroll .eb-emoji-cell")
        classic = set(other.eval_on_selector_all("#eb-emoji-scroll .eb-emoji-cell", "n => n.map(b => b.dataset.token)"))
        other.close()
        unicode_only = {t for t in classic if not t.startswith("<")}
        print("EMOJI classic", len(unicode_only), "missing", len(unicode_only - have), flush=True)
        return len(unicode_only) > 200 and not unicode_only - have
    step("S1 every standard emoji Classic offers is offered", every_classic_emoji)
    def by_category():
        page.fill("#emoji-search", "animals")
        page.wait_for_timeout(300)
        found = page.locator("#emoji-grid [data-emoji]").count()
        page.fill("#emoji-search", "")
        page.wait_for_timeout(300)
        return found >= 45  # Classic shows 45 for this search
    step("S1 emoji search by Classic's category name", by_category)
    step("S1 no blank emoji button", lambda: page.locator("#emoji-grid [data-emoji='']").count() == 0)
    step("S1 application emojis are listed", lambda: page.locator("#emoji-grid [data-emoji='<:appmoji:666666666666666666>']").count() == 1)
    close_dialogs(page)

    def mention_cancel():
        open_text(page)
        box = page.locator("#blocks textarea:visible").first
        box.click()
        before = box.input_value()
        page.click("#insert-mention")
        page.click("#mention-close")
        return not page.is_visible("#mention-panel") and box.input_value() == before
    step("S1 closing the mention panel inserts nothing", mention_cancel)

    def json_status():
        more(page, "#json-btn")
        page.click("#json-tab-import")
        page.fill("#json-input", '{"content":"a","embeds":[{"title":"t"}]}')
        ready = page.inner_text("#json-status")
        page.fill("#json-input", '{"foo":1}')
        bad = page.inner_text("#json-status")
        page.fill("#json-input", json.dumps({"content": "x" * 2100}))
        long = page.inner_text("#json-status")
        return (len(ready.split(" · ")) > 2 and ready.split(" · ")[1] == "message" and ready.startswith("Ready") and "Embeds: 1" in ready and "Fields: 0" in ready and "Buttons: 0" in ready
                and bad.startswith("Cannot import") and "2100" in long)
    step("S1 JSON status and summary before Import", json_status)

    def json_desc():
        page.click("#json-tab-discord")
        discord = page.inner_text("#json-mode-desc")
        page.click("#json-tab-import")
        return "Discord API" in discord and "Replace" in page.inner_text("#json-mode-desc")
    step("S1 JSON tab descriptions", json_desc)
    close_dialogs(page)

    def discord_download():
        more(page, "#json-btn")
        page.click("#json-tab-discord")
        with page.expect_download() as got:
            page.click("#json-discord-download")
        page.click("#json-tab-import")
        return got.value.suggested_filename.endswith(".json")
    step("S1 JSON Discord download", discord_download)
    step("S1 JSON dialog title", lambda: page.inner_text("#json-title") == "JSON")

    def json_warnings():
        page.fill("#json-input", '{"content":"a","buttons":[],"bogus_key":1}')
        page.click("#json-import-btn")
        page.wait_for_timeout(700)
        return "bogus_key" in page.inner_text("#json-report")
    step("S1 JSON import lists what it could not map", json_warnings)
    def import_undo():
        close_dialogs(page)
        json_import(page, '{"content":"keep-me"}')
        json_import(page, '{"content":"replacement"}')
        page.click("#undo-btn")
        page.wait_for_timeout(500)
        shown = page.inner_text("#preview")
        more(page, "#json-btn")
        return "keep-me" in shown and "replacement" not in shown
    step("S1 an import can be undone", import_undo)
    def asks_before_replacing():
        close_dialogs(page)  # the previous step leaves the JSON dialog open
        json_import(page, '{"content":"mine"}')
        page.asked.clear()
        page.decline = True
        try:
            json_import(page, '{"content":"theirs"}')
        finally:
            page.decline = False
        shown = page.inner_text("#preview")
        return len(page.asked) == 1 and "Replace" in page.asked[0] and "mine" in shown and "theirs" not in shown
    step("S1 import asks before replacing a draft, and No keeps it", asks_before_replacing)
    def empty_not_asked():
        more(page, "#reset-draft")
        more(page, "#reset-draft")
        page.wait_for_timeout(500)
        page.asked.clear()
        json_import(page, '{"content":"fresh"}')
        return not page.asked and "fresh" in page.inner_text("#preview")
    step("S1 import into an empty draft does not ask", empty_not_asked)
    more(page, "#json-btn")  # the Close button check below needs it open
    def undo_keeps_files():
        close_dialogs(page)
        json_import(page, '{"content":"with file"}')
        add(page, "attachments")
        page.locator("input[data-file-input-for]").set_input_files({"name": "keep.png", "mimeType": "image/png", "buffer": PNG})
        page.wait_for_timeout(900)
        json_import(page, '{"content":"other"}')
        page.wait_for_timeout(900)
        page.click("#undo-btn")
        page.wait_for_timeout(900)
        restored = page.locator("#preview img[src^='blob:']").count() == 1
        before = len(SENT)
        got = send(page)
        return restored and len(SENT) > before and got == {"multipart": True}
    step("S1 undo after an import brings the attached file back and it still sends", undo_keeps_files)
    def draft_one_undo():
        close_dialogs(page)
        json_import(page, '{"content":"before draft"}')
        more(page, "#classic-draft-btn")
        page.wait_for_timeout(2000)
        page.click("#undo-btn")
        page.wait_for_timeout(900)
        return "before draft" in page.inner_text("#preview")
    step("S1 one undo reverts a Classic draft import that had a file", draft_one_undo)
    def reset_undo_keeps_files():
        close_dialogs(page)
        json_import(page, '{"content":"reset me"}')
        add(page, "attachments")
        page.locator("input[data-file-input-for]").set_input_files({"name": "r.png", "mimeType": "image/png", "buffer": PNG})
        page.wait_for_timeout(900)
        more(page, "#reset-draft")
        more(page, "#reset-draft")
        page.wait_for_timeout(900)
        page.click("#undo-btn")
        page.wait_for_timeout(900)
        return page.locator("#preview img[src^='blob:']").count() == 1
    step("S1 undo after Reset brings the attached file back", reset_undo_keeps_files)
    more(page, "#json-btn")
    step("S1 JSON Close button", lambda: (page.click("#json-dialog button[value='close']"), not page.is_visible("#json-input"))[-1])

    def toasts():
        json_import(page, '{"content":"status"}')
        send(page)
        good = page.locator("#toast").text_content()
        json_import(page, '{"content":"status two"}')
        page.wait_for_timeout(3000)  # let the first toast go
        FAIL_SEND[0] = True
        send(page)
        FAIL_SEND[0] = False
        bad = page.locator("#toast").text_content()
        return "sent" in good.lower() and bad and "sent to Discord" not in bad
    step("S1 send success and failure are both reported", toasts)

    def two_actions():
        more(page, "#actionsets-btn")
        page.click("#as-new")
        page.fill("#as-name", "Two")
        if not page.locator("#as-actions textarea").count():
            page.click("#as-add-action")
        page.click("#as-add-action")
        page.locator("#as-actions textarea").nth(0).fill("first")
        page.locator("#as-actions textarea").nth(1).fill("second")
        page.click("#as-save")
        page.wait_for_timeout(900)
        saved = execute_rows("SELECT value FROM guild_settings_kv WHERE key LIKE 'action_set:%' AND value LIKE '%Two%'")
        return saved and "first" in saved[0][0] and "second" in saved[0][0]
    step("S1 a second action can be added to a set", two_actions)
    step("S1 Action Sets Close button", lambda: (page.click("#actionsets-dialog button[value='close']"), not page.is_visible("#as-name"))[-1])
    check("S1 no page errors", not page.errors, page.errors)
    ctx.close()

    doc = {"content": "menu", "action_select_menus": [{"id": "m1", "placeholder": "Pick", "options": [
        {"id": "o1", "label": "R", "value": "r", "action_set_id": "as_other"}]}],
        "action_sets": [{"id": "as_other", "name": "Banner", "actions": [{"type": "send_message", "message": "m"}]}]}
    execute("INSERT OR REPLACE INTO embed_templates (guild_id,name,data) VALUES (?,?,?)", (str(GUILD), "banner", json.dumps(doc)))
    ctx, page = fresh(browser)
    STEP_PAGE[0] = page
    page.set_default_timeout(6000)
    editor(page)

    def banner():
        more(page, "#templates-btn")
        page.wait_for_selector("#template-select option[value='banner']", state="attached")
        page.select_option("#template-select", "banner")
        page.click("#template-load")
        page.wait_for_timeout(4000)  # outlives a toast
        if not page.is_visible("#portable-banner"):
            return False
        page.click("#portable-import")
        page.wait_for_timeout(1200)
        return not page.is_visible("#portable-banner")
    step("S1 carried Action Sets show a banner that stays until saved", banner)
    ctx.close()


def shared_pages(browser):
    """Minigames and Shop Designer share code with Classic: exercise both."""
    ctx, page = fresh(browser)
    STEP_PAGE[0] = page
    page.set_default_timeout(6000)

    def minigames():
        page.goto(BASE + "/minigames/builder", wait_until="domcontentloaded")
        page.wait_for_selector("#mb-embed-editor input, #mb-embed-editor textarea", state="attached")
        field = page.locator("#mb-embed-editor input[type=text]:visible, #mb-embed-editor textarea:visible").first
        field.fill("SharedCheck")
        page.wait_for_timeout(700)
        return "SharedCheck" in page.inner_text("#mb-preview")
    step("shared: Minigames embed editor updates its preview", minigames)

    def shop():
        page.goto(BASE + "/shop-designer", wait_until="domcontentloaded")
        rows = page.locator("#sd-embed-rail [data-rail-row]")
        rows.first.wait_for(state="attached")
        page.evaluate("document.querySelectorAll('#content-area details').forEach(d => d.open = true)")
        before = rows.count()
        page.click("#sd-embed-rail [data-rail-action='addEmbed'] >> nth=0")
        page.wait_for_timeout(600)
        page.locator("#sd-embed-inspector input[type=text]:visible, #sd-embed-inspector textarea:visible").first.fill("ShopCheck")
        page.wait_for_timeout(900)
        return rows.count() > before

    step("shared: Shop Designer adds an embed and accepts input (preview needs products: not covered)", shop)
    check("shared: no page errors", not page.errors, page.errors)
    ctx.close()


def observe_classic(browser):
    ctx, page = fresh(browser)
    page.set_default_timeout(6000)
    text = lambda sel: " ".join((page.locator(sel).text_content() or "").split())
    shown = lambda sel: page.is_visible(sel)
    see = lambda row, what: print(f"OBS {row}: {what}", flush=True)
    page.goto(BASE + "/embed-builder", wait_until="domcontentloaded")
    page.wait_for_selector("#eb-embeds-list > *")
    page.wait_for_timeout(1200)
    see("eb-action-rows-status (empty)", text("#eb-action-rows-status"))
    see("eb-embed-counter", text("#eb-embed-counter"))
    see("eb-attach-counter (empty)", text("#eb-attach-counter"))
    see("eb-mobile-preview-badge (empty, visible)", shown("#eb-mobile-preview-badge"))
    see("eb-dropzone", text("#eb-dropzone"))
    with page.expect_file_chooser() as chooser:
        page.click("#eb-file-browse")
    chooser.value.set_files({"name": "a.png", "mimeType": "image/png", "buffer": PNG})
    page.wait_for_timeout(600)
    see("eb-file-browse", "opens the file chooser; counter then: " + text("#eb-attach-counter"))
    page.locator("#eb-dropzone").evaluate("""n => { const d = new DataTransfer(); d.items.add(new File(['x'], 'b.txt'));
        n.dispatchEvent(new DragEvent('drop', {bubbles: true, cancelable: true, dataTransfer: d})); }""")
    page.wait_for_timeout(600)
    see("eb-dropzone drop", "counter then: " + text("#eb-attach-counter"))
    page.click("#eb-toggle-btn-form")
    page.select_option("#eb-btn-role", ROLE)
    page.fill("#eb-btn-label", "B")
    page.click("#eb-add-btn")
    page.wait_for_timeout(600)
    see("eb-action-rows-status (one button)", text("#eb-action-rows-status"))
    see("eb-mobile-preview-badge (one button)", text("#eb-mobile-preview-badge"))
    page.click("#eb-emoji-btn")
    page.wait_for_selector("#eb-emoji-scroll .eb-emoji-cell")
    see("eb-emoji-hover-bar (idle)", text("#eb-emoji-hover-bar"))
    page.hover("#eb-emoji-scroll .eb-emoji-cell >> nth=0")
    see("eb-emoji-hover-bar (hover)", page.inner_html("#eb-emoji-hover-bar")[:120])
    page.fill("#eb-emoji-search", "animals")
    page.wait_for_timeout(300)
    see("eb-emoji-search by category 'animals'", page.locator("#eb-emoji-scroll .eb-emoji-cell").count())
    page.keyboard.press("Escape")
    page.mouse.click(5, 5)
    page.fill("#eb-content", "hi")
    page.click("#eb-mention-btn")
    page.click("#eb-mention-cancel")
    see("eb-mention-cancel", f"modal visible={shown('#eb-mention-modal')}, content={page.input_value('#eb-content')!r}")
    page.click("#eb-json-bridge-btn")
    see("eb-json-modal-title", text("#eb-json-modal-title"))
    see("eb-json-mode-desc (import)", text("#eb-json-mode-desc"))
    page.fill("#eb-json-input", "")
    page.locator("#eb-json-input").dispatch_event("input")
    page.wait_for_timeout(600)
    see("eb-json-status-badge (empty box)", text("#eb-json-status-badge"))
    page.fill("#eb-json-input", '{"content":"a","embeds":[{"title":"t"}]}')
    page.wait_for_timeout(700)
    see("eb-json-status-badge (valid)", text("#eb-json-status-badge"))
    see("eb-json-format-badge (valid)", text("#eb-json-format-badge"))
    see("eb-json-summary-text", text("#eb-json-summary-text"))
    page.fill("#eb-json-input", '{"content":"' + "x" * 2100 + '"}')
    page.wait_for_timeout(700)
    see("eb-json-warning-box (2100 chars)", f"visible={shown('#eb-json-warning-box')}: " + text("#eb-json-warning-list")[:160])
    see("eb-json-apply-btn with a warning, disabled", page.is_disabled("#eb-json-apply-btn"))
    for tab in page.locator(".eb-json-tab").all()[1:]:
        tab.click()
        see("eb-json-mode-desc (" + " ".join(tab.text_content().split()) + ")", text("#eb-json-mode-desc"))
    page.click("#eb-json-modal-close")
    # The channel picker is a CDN widget (blocked here): put the option in by hand.
    page.eval_on_selector("#eb-send-channel", "(n, id) => { n.add(new Option('c', id)); n.value = id; }", CHANNEL)
    before = len(SENT)
    page.click("#eb-send-btn")
    see("eb-send-btn confirmation", text("#confirm-message"))
    page.click("#confirm-ok")
    page.wait_for_timeout(2500)
    see("eb-status after send", f"{text('#eb-status')!r}, messages posted {len(SENT) - before}, page says: " +
        " | ".join(page.locator(".toast").all_text_contents())[:160])
    page.click("#eb-new-action-set-btn")
    before = page.locator("#eb-as-actions-list > *").count()
    page.click("#eb-as-add-action-btn")
    see("eb-as-add-action-btn", f"action rows {before} -> {page.locator('#eb-as-actions-list > *').count()}")
    page.click("#eb-as-cancel-btn")
    doc = {"content": "m", "action_select_menus": [{"id": "m", "placeholder": "p", "options": [
        {"id": "o", "label": "l", "value": "v", "action_set_id": "as_obs"}]}],
        "action_sets": [{"id": "as_obs", "name": "Obs", "actions": [{"type": "send_message", "message": "m"}]}]}
    execute("INSERT OR REPLACE INTO embed_templates (guild_id,name,data) VALUES (?,?,?)", (str(GUILD), "obs", json.dumps(doc)))
    page.reload()
    page.wait_for_selector("#eb-embeds-list > *")
    page.wait_for_timeout(1200)
    page.select_option("#eb-template-select", "obs")
    page.click("#eb-load-template-btn")
    page.wait_for_timeout(4000)
    see("eb-portable-sets-banner (4 s after load)", f"visible={shown('#eb-portable-sets-banner')}: " + text("#eb-portable-sets-text"))
    ctx.close()


def execute_rows(sql):
    import sqlite3
    from scripts.phase1_support import DB_FILE
    con = sqlite3.connect(DB_FILE)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def persisted(role):
    for (table,) in execute_rows("SELECT name FROM sqlite_master WHERE type='table'"):
        cols = [c[1] for c in execute_rows(f"PRAGMA table_info({table})")]
        if "role_id" in cols and execute_rows(f"SELECT 1 FROM {table} WHERE CAST(role_id AS TEXT)='{role}'"):
            return True
    return False


with sync_playwright() as pw:
    b = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE", "/tmp/chromium"),
                           args=["--no-sandbox"])
    try:
        run(b)
    finally:
        b.close()
        server.shutdown()
print(f"\n{sum(RESULTS)} passed, {len(RESULTS) - sum(RESULTS)} failed")
sys.exit(0 if all(RESULTS) else 1)
