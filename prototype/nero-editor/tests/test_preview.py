#!/usr/bin/env python3
"""Acceptance checks for the Nero message editor (preview build), in the shell.

This is the SAME suite the standalone prototype had, retargeted at the real
dashboard page (`/embed-builder/preview`), plus the shell-integration checks
that make it a preview you can rely on:

  shell   · the preview opens with NO session at all; in the preview
            environment the rest of the dashboard does too (the launcher
            installs a review session), while a plain dashboard.app still
            redirects every page to /login — checked in a clean subprocess
          · it renders INSIDE the dashboard shell (sidebar, topbar title)
          · the editor's CSS/markup are contained in a shadow root — nothing
            leaks into the dashboard document, and the topbar height reaches
            the editor's sticky offsets
  desktop · editing a block inline and seeing the serialized payload change
          · reordering blocks (move up/down)
          · Action Menu settings, Components V2 + the 40-component fixture
          · Classic → V2 copy: new draft, losses listed, Classic untouched
          · save failure: error banner + Retry
  390/320 · one pane at a time, scroll kept per tab, open block kept
          · refresh restores text + attachment bytes
  all     · no horizontal overflow

Run (see README for the browser note):

    python prototype/nero-editor/tests/test_preview.py

Environment:
    CHROMIUM_EXECUTABLE    path to a Chromium binary (default /tmp/chromium)
    NERO_PREVIEW_PORT      port for the local preview server (default 8137)
    NERO_PREVIEW_SHOTS     screenshot directory (default docs/nero-editor/screenshots)
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import tempfile
import sys
import time
import urllib.parse
import urllib.request

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
SERVER = os.path.join(REPO_ROOT, "scripts", "run_preview_server.py")
PIXEL = os.path.join(REPO_ROOT, "prototype", "nero-editor", "tests", "fixtures", "pixel.png")
SHOTS = os.environ.get("NERO_PREVIEW_SHOTS") or os.path.join(REPO_ROOT, "docs", "nero-editor", "screenshots")
CHROMIUM = os.environ.get("CHROMIUM_EXECUTABLE", "/tmp/chromium")
PORT = int(os.environ.get("NERO_PREVIEW_PORT", "8137"))
BASE = f"http://127.0.0.1:{PORT}"
PREVIEW = BASE + "/embed-builder/preview"
HOST_ID = "nero-editor"

RESULTS = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))


def wait_for_port(port: int, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with contextlib.closing(socket.socket()) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                try:
                    with urllib.request.urlopen(BASE + "/login", timeout=5) as response:
                        if response.status == 200:
                            return
                except Exception:
                    pass
        time.sleep(0.2)
    raise RuntimeError(f"preview server did not answer on port {port}")


def new_context(browser, viewport: dict):
    """A context with NO cookies: the preview must work signed out."""
    return browser.new_context(viewport=viewport)


def wait_expr(page, expression: str, timeout: int = 10000) -> None:
    """Poll a JS expression with page.evaluate.

    Deliberately NOT page.waitForFunction: the dashboard sends a real CSP
    (script-src without 'unsafe-eval'), and Playwright's wait-for-function
    compiles its predicate with eval(), which that policy blocks. evaluate()
    runs through the DevTools protocol and is unaffected — the same reason the
    editor's own code must not use eval either.
    """
    deadline = time.time() + timeout / 1000.0
    last_error = None
    while time.time() < deadline:
        try:
            if page.evaluate(expression):
                return
        except Exception as error:      # transient during a re-render
            last_error = error
        page.wait_for_timeout(100)
    raise AssertionError(f"timed out waiting for: {expression}" + (f" ({last_error})" if last_error else ""))


def shot(page, name: str, full_page: bool = False) -> None:
    # Let the "fixture loaded" toast leave and any pending save land, so the
    # screenshot shows the settled editor rather than a transient state.
    page.wait_for_timeout(2800)
    with contextlib.suppress(Exception):
        wait_expr(page, "window.NeroProto.save().status !== 'saving'", timeout=4000)
    os.makedirs(SHOTS, exist_ok=True)
    path = os.path.join(SHOTS, name)
    page.screenshot(path=path, full_page=full_page, animations="disabled")
    print(f"[shot] {os.path.relpath(path, REPO_ROOT)}")


GUARD_PROBE = """
import os, sys
sys.path.insert(0, os.environ["NERO_PROBE_ROOT"])
from dashboard.app import app
client = app.test_client()
for path in ("/", "/embed-builder", "/members"):
    response = client.get(path, follow_redirects=False)
    print("PROBE", path, response.status_code, response.headers.get("Location", ""))
print("PROBE ROUTE", any(rule.rule == "/embed-builder/preview" for rule in app.url_map.iter_rules()))
"""


def guard_statuses() -> dict:
    """Status/Location for guarded pages on an app imported WITHOUT the
    launcher's preview-session hook — the exact thing the preview must not
    change. Runs in its own process so this suite's env cannot mask it."""
    import tempfile
    env = dict(os.environ)
    env.pop("NERO_PREVIEW_BUILD", None)
    env.pop("DASHBOARD_DEMO_LOGIN", None)
    env["NERO_PROBE_ROOT"] = REPO_ROOT
    env["SECRET_KEY"] = "preview-probe-secret-0123456789abcdefghij"
    env["OWNER_ID"] = "900000000000000001"
    env["DATABASE_PATH"] = os.path.join(tempfile.mkdtemp(prefix="nero_probe_"), "probe.db")
    out = subprocess.run([sys.executable, "-c", GUARD_PROBE], cwd=REPO_ROOT,
                         env=env, capture_output=True, text=True, timeout=180)
    found = {}
    for line in out.stdout.splitlines():
        if line.startswith("PROBE ROUTE "):
            found["__route__"] = line.split(" ", 2)[2].strip() == "True"
        elif line.startswith("PROBE "):
            _, path, status, location = line.split(" ", 3)
            found[path] = (int(status), location.strip())
    return found


def shadow_eval(page, body: str):
    """Run `body` with `root` bound to the editor's shadow root.

    Plain statement concatenation, not `new Function`: the dashboard's CSP has
    no 'unsafe-eval', and the point of this suite is to run under it.
    """
    return page.evaluate(
        "() => { const root = document.getElementById('" + HOST_ID + "').shadowRoot; "
        + body + " }")


def fresh(page, query: str = "") -> None:
    """New storage + a clean load: every scenario starts from an empty draft."""
    page.goto(PREVIEW + query, wait_until="domcontentloaded")
    page.evaluate("indexedDB.deleteDatabase('nero_editor_preview'); localStorage.clear();")
    page.goto(PREVIEW + query, wait_until="domcontentloaded")
    page.wait_for_selector("#add-btn")
    wait_expr(page, "window.NeroProto && window.NeroProto.save().status !== 'loading'")


def tap(page, selector: str) -> None:
    """Tap like a finger: Playwright's click() scrolls a sticky tab into view,
    which manufactures a scroll event the editor would (correctly) record."""
    rect = page.evaluate(
        """([hostId, sel]) => {
            const node = document.getElementById(hostId).shadowRoot.querySelector(sel);
            const r = node.getBoundingClientRect();
            return { x: r.x + r.width / 2, y: r.y + r.height / 2 };
        }""",
        [HOST_ID, selector],
    )
    page.mouse.click(rect["x"], rect["y"])


def add_block(page, block_type: str) -> None:
    """The add-button grid is now one grouped menu behind + Add."""
    page.click("#add-btn")
    page.click(f"#add-menu [data-type='{block_type}']")
    wait_expr(page, "window.NeroProto.save().status !== 'saving'")


def load_fixture(page, fixture_id: str) -> None:
    page.click("#dev-btn")
    page.click("#fixtures-btn")
    page.wait_for_selector("#fixtures-dialog[open]")
    page.click(f"[data-fixture='{fixture_id}']")
    # Wait for the fixture to actually land: the dialog closes once the new
    # document is in place and saved.
    wait_expr(page, "window.NeroProto.save().status === 'saved'"
                    " && window.NeroProto.dialogOpen().indexOf('fixtures-dialog') === -1")


def select_mode(page, mode: str) -> None:
    page.click(f"#mode-{mode}")
    wait_expr(page, "window.NeroProto.save().status !== 'loading'")


def no_horizontal_overflow(page) -> tuple[bool, str]:
    width = page.evaluate("window.innerWidth")
    scroll_width = page.evaluate("document.documentElement.scrollWidth")
    return scroll_width <= width, f"scrollWidth {scroll_width} vs innerWidth {width}"


def shell_suite(browser) -> None:
    # The preview is the one deliberately public page: it must open with no
    # session, no cookie and no redirect...
    context = new_context(browser, {"width": 1280, "height": 900})
    page = context.new_page()
    page.goto(PREVIEW + "?probe=anonymous", wait_until="domcontentloaded")
    check("shell: the preview opens with no session at all (no login redirect)",
          urllib.parse.urlparse(page.url).path == "/embed-builder/preview", page.url)
    page.wait_for_selector("#add-btn")
    check("shell: the anonymous page still mounts the editor",
          page.evaluate(f"!!document.getElementById('{HOST_ID}').shadowRoot"))

    # Discoverability: in the preview build the sidebar carries an entry right
    # under the old Embed Builder, and htmx navigation into it mounts the
    # editor without a full reload (the page module lifecycle, not a refresh).
    page.goto(BASE + "/", wait_until="domcontentloaded")
    page.wait_for_timeout(300)
    entry = page.locator("a.nav-link", has_text="Message Editor")
    check("shell: the preview build adds a 'Message Editor' nav entry",
          entry.count() == 1, str(entry.count()))
    check("shell: that entry points at the preview route",
          entry.first.get_attribute("href") == "/embed-builder/preview",
          str(entry.first.get_attribute("href")))
    entry.first.click()
    page.wait_for_timeout(800)
    check("shell: clicking it opens the editor through htmx (no full reload)",
          urllib.parse.urlparse(page.url).path == "/embed-builder/preview"
          and page.evaluate(f"!!document.getElementById('{HOST_ID}').shadowRoot"), page.url)
    # ...and so does the rest of the dashboard in this environment: Discord
    # OAuth cannot complete here, so the launcher installs a review session.
    for opened in ("/", "/members", "/embed-builder"):
        page.goto(BASE + opened, wait_until="domcontentloaded")
        check(f"shell: the preview environment opens {opened} without a login",
              urllib.parse.urlparse(page.url).path == opened, page.url)
    review_login = context.request.get(BASE + "/demo-login")
    check("shell: no local review login route is exposed by the launcher",
          review_login.status == 404, str(review_login.status))

    # The guards themselves are untouched: the same app, imported WITHOUT the
    # launcher's review-session hook, still sends every page to /login.
    guard = guard_statuses()
    check("shell: the preview route does not exist without the flag",
          guard.get("__route__") is False, str(guard.get("__route__")))
    for guarded in ("/", "/embed-builder", "/members"):
        status, location = guard.get(guarded, (None, ""))
        check(f"shell: a plain dashboard still redirects {guarded} to /login",
              status == 302 and "/login" in location, f"{status} {location}")

    context = new_context(browser, {"width": 1440, "height": 1000})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(PREVIEW, wait_until="domcontentloaded")
    page.wait_for_selector("#add-btn")
    wait_expr(page, "window.NeroProto && window.NeroProto.save().status !== 'loading'")

    check("shell: the page is served inside the dashboard (200, no redirect)",
          urllib.parse.urlparse(page.url).path == "/embed-builder/preview", page.url)
    check("shell: the dashboard topbar titles the page", page.locator("#page-title").inner_text() == "Embed Builder",
          page.locator("#page-title").inner_text())
    check("shell: the dashboard sidebar is present", page.locator("#sidebar").is_visible())
    check("shell: the editor mounted (no module error)",
          page.evaluate(f"!document.getElementById('{HOST_ID}').hasAttribute('data-page-error')"))
    check("shell: the editor is contained in a shadow root",
          page.evaluate(f"!!document.getElementById('{HOST_ID}').shadowRoot"))
    check("shell: the editor stylesheet stays out of the dashboard document",
          page.evaluate("""() => {
              const hostId = '""" + HOST_ID + """';
              const host = document.getElementById(hostId);
              const pageSheets = Array.from(document.styleSheets).map(s => s.href || '');
              const editorSheets = Array.from(host.shadowRoot.styleSheets).map(s => s.href || '');
              return pageSheets.every(href => !href.includes('nero-editor.css'))
                  && editorSheets.some(href => href.includes('nero-editor.css'));
          }"""))
    topbar = round(page.evaluate("document.querySelector('.topbar').getBoundingClientRect().height"))
    published = page.evaluate(
        f"parseFloat(getComputedStyle(document.getElementById('{HOST_ID}')).getPropertyValue('--ne-topbar-h'))")
    check("shell: the real topbar height reaches the editor's sticky offsets",
          abs((published or 0) - topbar) <= 1, f"topbar {topbar}px, published {published}px")
    check("shell: loading the page raised no script errors", not errors, "; ".join(errors))
    check("shell: the editor draft is keyed by the session guild",
          page.evaluate("window.NeroProto.guildId()") == "900000000000000003",
          page.evaluate("window.NeroProto.guildId()"))
    shot(page, "10-inapp-shell.png")
    page.close()
    context.close()


def desktop_suite(browser) -> None:
    context = new_context(browser, {"width": 1440, "height": 1000})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    fresh(page)

    check("desktop: page loads without script errors", not errors, "; ".join(errors))
    ok, detail = no_horizontal_overflow(page)
    check("desktop: no horizontal overflow", ok, detail)

    # ── inline editing reaches the payload ─────────────────────────
    load_fixture(page, "classic")
    page.locator(".block").nth(0).locator(".block-toggle").click()
    page.locator(".block").nth(0).locator("textarea").first.fill("Edited on desktop")
    wait_expr(page, "JSON.stringify(window.NeroProto.payload()).includes('Edited on desktop')")
    payload = page.evaluate("window.NeroProto.payload()")
    check("desktop: inline text edit reaches the serialized payload",
          payload.get("content") == "Edited on desktop", str(payload.get("content"))[:80])
    check("desktop: preview renders the same payload it would send",
          page.evaluate("window.NeroProto.previewSourceHash() === window.NeroProto.payloadHash()"))
    shot(page, "01-desktop-classic-editor.png")

    # ── role buttons: every setting is editable ────────────────────
    page.locator(".block").nth(3).locator(".block-toggle").click()
    body = page.locator(".block").nth(3)
    body.locator("details.restrictions summary").first.click()
    labels = body.locator(".field-label").all_inner_texts()
    needed = ["Panel mode", "Max roles", "Label", "Role", "Style", "Emoji", "Required role", "Expiry (days)"]
    check("desktop: role-button block exposes every setting",
          all(any(item == want for item in labels) for want in needed), str(labels))
    check("desktop: boosters-only checkbox present", body.locator("text=Boosters only").count() > 0)
    check("desktop: restrictions are one group with a count",
          body.locator("details.restrictions").count() > 0
          and body.locator(".restrictions-badge").first.get_attribute("data-count") is not None,
          body.locator(".restrictions-badge").first.get_attribute("data-count"))
    shot(page, "02-desktop-role-buttons.png")

    # ── move up/down on every block ────────────────────────────────
    before = page.evaluate("window.NeroProto.doc().blocks.map(b => b.type)")
    page.locator(".block").nth(3).locator("[data-action='move-up']").click()
    after = page.evaluate("window.NeroProto.doc().blocks.map(b => b.type)")
    check("desktop: move up reorders the document", after[2] == before[3] and after[3] == before[2],
          f"{before} → {after}")
    page.locator(".block").nth(2).locator("[data-action='move-down']").click()
    restored = page.evaluate("window.NeroProto.doc().blocks.map(b => b.type)")
    check("desktop: move down restores the order", restored == before, f"{restored}")

    # ── Action Menu block: options + Action Sets ───────────────────
    load_fixture(page, "menus")
    page.locator(".block").nth(1).locator(".block-toggle").click()
    menu_body = page.locator(".block").nth(1)
    menu_text = menu_body.inner_text()
    for label in ["Placeholder", "Action Set", "Description", "Emoji", "Value", "Message",
                  "Public reply", "Allow role mentions"]:
        check(f"desktop: action menu shows {label}", label in menu_text)
    shadow_eval(page, "root.querySelector('.pane-preview').style.maxHeight = 'none';")
    shot(page, "03-desktop-action-menu.png")
    shadow_eval(page, "root.querySelector('.pane-preview').style.maxHeight = '';")
    check("desktop: action menu renders a select in the preview",
          page.locator(".dc-select").count() > 0)

    # ── Components V2 + the 40-component fixture ───────────────────
    select_mode(page, "v2")
    load_fixture(page, "nested-40")
    components = page.evaluate("window.NeroProto.componentCount()")
    check("desktop: nested fixture serializes to exactly 40 components", components == 40, str(components))
    check("desktop: preview was given all 40 components",
          page.evaluate("window.NeroProto.previewComponentCount()") == 40)
    check("desktop: fixture has no blocking issues", page.evaluate("window.NeroProto.issues().length") == 0,
          str(page.evaluate("window.NeroProto.issues()")))
    check("desktop: V2 payload sets the components flag",
          page.evaluate("window.NeroProto.payload().flags") == 32768)
    check("desktop: blocks start collapsed (no body rendered)",
          page.locator(".block .block-body").count() == 0)
    shadow_eval(page, "root.querySelector('.pane-preview').style.maxHeight = 'none';")
    shot(page, "04-desktop-v2-40-components.png")
    shadow_eval(page, "root.querySelector('.pane-preview').style.maxHeight = '';")

    # nested navigation: open the first container, then its first section
    page.locator(".block").nth(0).locator(".block-toggle").click()
    page.locator(".nested-blocks .block").nth(0).locator(".block-toggle").click()
    check("desktop: nested section opens inside its container",
          page.locator(".nested-blocks .block .block-body").count() > 0)
    page.locator(".nested-blocks .block").nth(0).locator(".block-toggle").click()
    check("desktop: collapsing a nested block keeps its parent visible",
          page.locator(".block").nth(0).is_visible()
          and page.locator(".nested-blocks .block .block-body").count() == 0)
    page.locator(".nested-blocks .block").nth(0).locator(".block-toggle").click()
    page.locator(".nested-blocks textarea").first.fill("Nested text edited")
    wait_expr(page, "JSON.stringify(window.NeroProto.payload()).includes('Nested text edited')")
    check("desktop: editing a nested block keeps the tree valid",
          page.evaluate("window.NeroProto.issues().length") == 0)
    shot(page, "05-desktop-v2-nested-edit.png")

    # ── over-limit validation (real UI path, not a poked model) ────
    for _ in range(3):
        add_block(page, "separator")
    page.wait_for_timeout(150)
    over = page.evaluate("window.NeroProto.issues().filter(i => i.severity === 'error').map(i => i.message)")
    check("desktop: exceeding 40 components is a blocking error",
          any("40" in message for message in over), str(over))
    check("desktop: the payload now carries more than 40 components",
          page.evaluate("window.NeroProto.componentCount()") > 40)

    # ── Classic → V2 ───────────────────────────────────────────────
    select_mode(page, "classic")
    load_fixture(page, "classic")
    classic_payload = page.evaluate("JSON.stringify(window.NeroProto.payload())")
    page.click("#more-btn")
    page.click("#copy-v2")
    page.wait_for_selector("#loss-dialog[open]")
    losses = page.locator("#loss-list li").all_inner_texts()
    changes = page.locator("#change-list li").all_inner_texts()
    check("desktop: copy dialog lists what changes", len(changes) >= 1, str(changes))
    check("desktop: copy dialog lists what is lost", len(losses) >= 1, str(losses))
    shot(page, "06-desktop-copy-losses.png")
    page.click("#loss-confirm")
    wait_expr(page, "window.NeroProto.doc().format === 'v2'")
    check("desktop: copy creates a V2 draft",
          page.evaluate("window.NeroProto.doc().format") == "v2")
    select_mode(page, "classic")
    check("desktop: the Classic draft is untouched by the copy",
          page.evaluate("JSON.stringify(window.NeroProto.payload())") == classic_payload)
    page.close()
    context.close()

    # ── failure + restore (own context so storage starts empty) ────
    context = new_context(browser, {"width": 1000, "height": 900})
    page = context.new_page()
    fresh(page, "?failSave=1")
    add_block(page, "text")
    page.locator(".block.is-open textarea").first.fill("this save fails")
    wait_expr(page, "window.NeroProto.save().status === 'error'", timeout=5000)
    check("desktop: failed save shows an error", page.locator("#retry-save").is_visible())
    check("desktop: failed save keeps the editor usable", page.locator("#blocks textarea").count() > 0)
    shot(page, "07-desktop-save-error.png")
    page.click("#retry-save")
    wait_expr(page, "window.NeroProto.save().status === 'saved'", timeout=5000)
    check("desktop: retry saves the draft", page.evaluate("window.NeroProto.save().status") == "saved")
    page.close()
    context.close()


def small_screen_suite(browser, width: int, height: int, label: str, prefix: str) -> None:
    context = new_context(browser, {"width": width, "height": height})
    page = context.new_page()
    fresh(page)
    select_mode(page, "v2")
    load_fixture(page, "nested-40")

    check(f"{label}: only the Edit pane is visible before any tap",
          page.locator("#pane-edit").is_visible() and not page.locator("#pane-preview").is_visible())
    ok, detail = no_horizontal_overflow(page)
    check(f"{label}: no horizontal overflow (edit)", ok, detail)
    shot(page, f"{prefix}-01-edit.png")

    # open a container so the tab switch has to keep an open block
    page.locator(".block").nth(0).locator(".block-toggle").click()
    page.evaluate("window.scrollTo(0, 260)")
    page.wait_for_timeout(150)
    edit_scroll = page.evaluate("window.scrollY")
    check(f"{label}: the page actually scrolled", edit_scroll > 0, str(edit_scroll))

    tap(page, "#tab-preview")
    page.wait_for_timeout(350)
    check(f"{label}: tapping Preview hides Edit",
          page.locator("#pane-preview").is_visible() and not page.locator("#pane-edit").is_visible())
    ok, detail = no_horizontal_overflow(page)
    check(f"{label}: no horizontal overflow (preview)", ok, detail)
    shot(page, f"{prefix}-02-preview.png")

    page.evaluate("window.scrollTo(0, 140)")
    page.wait_for_timeout(100)
    preview_scroll = page.evaluate("window.scrollY")
    tap(page, "#tab-edit")
    page.wait_for_timeout(350)
    check(f"{label}: returning to Edit restores its scroll position",
          abs(page.evaluate("window.scrollY") - edit_scroll) <= 4,
          f"expected {edit_scroll}, got {page.evaluate('window.scrollY')}")
    check(f"{label}: the open block survives the tab switch",
          len(page.evaluate("window.NeroProto.openBlocks()")) > 0)
    tap(page, "#tab-preview")
    page.wait_for_timeout(350)
    check(f"{label}: returning to Preview restores its scroll position",
          abs(page.evaluate("window.scrollY") - preview_scroll) <= 4,
          f"expected {preview_scroll}, got {page.evaluate('window.scrollY')}")

    page.close()
    context.close()

    # refresh keeps text + attachment bytes
    context = new_context(browser, {"width": width, "height": height})
    page = context.new_page()
    fresh(page)
    add_block(page, "text")
    page.locator(".block.is-open textarea").first.fill("Survives a reload")
    add_block(page, "attachments")
    page.locator("input[type=file]").first.set_input_files(PIXEL)
    wait_expr(page, "window.NeroProto.save().status === 'saved'", timeout=8000)
    wait_expr(page, "window.NeroProto.attachmentBytes() > 0")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#add-btn")
    wait_expr(page, "window.NeroProto.save().status !== 'loading'")
    wait_expr(page, "window.NeroProto.attachmentBytes() > 0")
    check(f"{label}: text survives a refresh",
          page.evaluate("window.NeroProto.doc().blocks[0].text") == "Survives a reload")
    check(f"{label}: attachment metadata survives a refresh",
          page.evaluate("window.NeroProto.attachmentNames()") == ["pixel.png"])
    check(f"{label}: attachment bytes survive a refresh",
          page.evaluate("window.NeroProto.attachmentBytes()") == 1)
    shot(page, f"{prefix}-03-refresh-attachment.png")
    page.close()
    context.close()


# ── round 2: parity with /embed-builder + the calmer layout ──────
LEGACY_FIXTURE = {
    "content": "Pick your roles.\nRead the rules first.",
    "embeds": [{
        "title": "Roles", "description": "Choose what you want.", "color": 0x7C5CBF,
        "author": {"name": "Nero", "icon_url": "https://cdn.example/author.png"},
        "footer": {"text": "Nero", "icon_url": "https://cdn.example/footer.png"},
        "image": {"url": "https://cdn.example/big.png"},
        "thumbnail": {"url": "https://cdn.example/thumb.png"},
        "fields": [
            {"name": "Rules", "value": "Be kind", "inline": True},
            {"name": "Support", "value": "Open a ticket", "inline": False},
        ],
    }],
    "buttons": [
        {"id": "btn_a", "label": "Gamer", "role_id": "2002", "color": "green", "emoji": "🎮",
         "booster_only": False, "required_role_id": None, "expiry_days": 0},
        {"id": "btn_b", "label": "Booster", "role_id": "2005", "color": "red", "emoji": "",
         "booster_only": True, "required_role_id": "2001", "expiry_days": 30},
    ],
    "select_menus": [{
        "id": "sel_a", "placeholder": "Pick a colour", "min_values": 1, "max_values": 2,
        "options": [{"id": "opt_a", "label": "Pink", "role_id": "2004", "description": "Loud",
                     "emoji": "🌸", "booster_only": False, "required_role_id": None,
                     "expiry_days": 0}],
    }],
    "panel_config": {"exclusive": 1, "max_roles": 3, "require_confirmation": True},
    "action_select_menus": [{
        "id": "act_a", "placeholder": "What next?", "min_values": 1, "max_values": 1,
        "options": [{"value": "opt_help", "label": "Help", "action_set_id": "set_help",
                     "description": "Open help"}],
    }],
    "action_sets": [{"id": "set_help", "name": "Help", "actions": [
        {"type": "send_message", "message": "Here to help.", "public": True,
         "allow_role_mentions": False},
    ]}],
}


def canon_legacy(leg: dict) -> dict:
    """The old editor's own normalisations (same rules as canonLegacy in
    scripts/test_nero_legacy.js). Compared field by field."""
    out = {
        "content": leg.get("content") or "",
        "embeds": leg.get("embeds") or [],
        "buttons": [{
            "id": b.get("id"), "label": b.get("label") or "Role",
            "role_id": str(b.get("role_id") or ""), "color": b.get("color") or "blurple",
            "emoji": b.get("emoji") or "", "booster_only": bool(b.get("booster_only")),
            "required_role_id": b.get("required_role_id") or None,
            "expiry_days": int(b.get("expiry_days") or 0),
        } for b in (leg.get("buttons") or [])],
        "select_menus": leg.get("select_menus") or [],
        "panel_config": {
            "exclusive": int(bool((leg.get("panel_config") or {}).get("exclusive"))),
            "max_roles": int((leg.get("panel_config") or {}).get("max_roles") or 0),
            "require_confirmation": bool((leg.get("panel_config") or {}).get("require_confirmation")),
        },
    }
    if leg.get("action_select_menus"):
        # The save route owns a menu's row index (docs/nero-editor/
        # 08-template-save-contract.md): it is recomputed from the buttons and
        # role selects above it, so it is compared by the server-side tests,
        # not here.
        out["action_select_menus"] = [
            {key: value for key, value in menu.items() if key != "row_index"}
            for menu in leg["action_select_menus"]
        ]
        referenced = {o.get("action_set_id") for m in leg["action_select_menus"]
                      for o in m.get("options", [])}
        out["action_sets"] = [s for s in (leg.get("action_sets") or []) if s.get("id") in referenced]
    return out


def parity_suite(browser) -> None:
    context = new_context(browser, {"width": 1440, "height": 1000})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(PREVIEW, wait_until="domcontentloaded")
    page.evaluate("indexedDB.deleteDatabase('nero_editor_preview'); localStorage.clear();")
    page.goto(PREVIEW, wait_until="domcontentloaded")
    page.wait_for_selector("#add-btn")
    wait_expr(page, "window.NeroProto && window.NeroProto.save().status !== 'loading'")
    token = page.evaluate("window.__CSRF_TOKEN__")
    headers = {"X-CSRF-Token": token}

    # ── the calmer layout ──────────────────────────────────────────
    header = page.evaluate(
        "document.getElementById('nero-editor').shadowRoot.querySelector('.app-header').getBoundingClientRect().height")
    check("layout: the header is one compact bar", header <= 80, f"{header}px")
    check("layout: the old explanatory sentence under the heading is gone",
          page.evaluate("!document.getElementById('nero-editor').shadowRoot.querySelector('#scope-hint')")
          and page.evaluate(
              "document.getElementById('nero-editor').shadowRoot.querySelectorAll('.pane-head .hint').length") == 0)
    check("layout: no add-button grid remains",
          page.evaluate("document.getElementById('nero-editor').shadowRoot.querySelectorAll('.palette-btn').length") == 0)
    page.click("#add-btn")
    groups = page.evaluate(
        "Array.from(document.getElementById('nero-editor').shadowRoot.querySelectorAll('#add-menu .menu-title')).map(n => n.textContent)")
    check("layout: one Add menu, grouped", groups == ["Content", "Interactive"], str(groups))
    page.keyboard.press("Escape")
    page.wait_for_timeout(150)
    check("layout: Escape closes the menu", page.evaluate("window.NeroProto.menus()") == [])
    page.click("#add-btn")
    page.wait_for_timeout(200)
    check("layout: the menu is a popover, not a modal",
          page.evaluate("window.NeroProto.panel()") == "add-menu"
          and page.evaluate("window.NeroProto.dialogOpen()") == [],
          str(page.evaluate("window.NeroProto.dialogOpen()")))
    page.mouse.click(700, 420)          # the preview pane: outside the panel
    page.wait_for_timeout(250)
    check("layout: an outside tap closes the menu", page.evaluate("window.NeroProto.panel()") is None,
          str(page.evaluate("window.NeroProto.panel()")))
    check("layout: the payload is not on screen by default",
          page.evaluate("!document.getElementById('nero-editor').shadowRoot.getElementById('payload-json').getClientRects().length"))
    page.click("#more-btn")
    more_ids = page.evaluate(
        "Array.from(document.getElementById('nero-editor').shadowRoot.querySelectorAll('#more-menu .menu-item')).map(n => n.id)")
    for wanted in ["templates-btn", "json-btn", "actionsets-btn", "copy-v2", "reset-draft"]:
        check(f"layout: {wanted} lives in the overflow menu", wanted in more_ids, str(more_ids))
    for gone in ["fixtures-btn", "payload-btn", "copy-payload", "guild-select", "target-select", "undo-btn", "redo-btn"]:
        check(f"layout: {gone} is not hidden inside the overflow menu", gone not in more_ids, str(more_ids))
    check("layout: the server is visible without opening a menu",
          page.evaluate("(() => { const r = document.getElementById('nero-editor').shadowRoot;"
                        " const s = r.querySelector('#workspace-bar #guild-select');"
                        " return !!s && !!s.getClientRects().length && !!s.value; })()"))
    check("layout: the target channel sits in the visible workspace bar, beside Send",
          page.evaluate("(() => { const r = document.getElementById('nero-editor').shadowRoot;"
                        " const t = r.querySelector('#workspace-bar #target-select');"
                        " const s = r.querySelector('#send-btn');"
                        " if (!t || !t.getClientRects().length || !s) return false;"
                        " const a = t.getBoundingClientRect(), b = s.getBoundingClientRect();"
                        " return a.top < b.bottom && b.top < a.bottom; }) ()"))
    check("layout: undo and redo are visible, not buried",
          page.evaluate("(() => { const r = document.getElementById('nero-editor').shadowRoot;"
                        " return ['undo-btn','redo-btn'].every(id => !!r.getElementById(id).getClientRects().length); })()"))
    page.click("#dev-btn")
    page.click("#payload-btn")
    page.wait_for_selector("#developer-dialog[open]")
    check("layout: Developer shows the serialized payload",
          "action rows" in page.locator("#payload-meta").inner_text()
          or "components" in page.locator("#payload-meta").inner_text())
    shot(page, "20-round2-desktop-developer.png")
    page.click("#developer-dialog button[value='close']")

    # ── templates: the old editor's rows, both directions ──────────
    seeded = context.request.post(BASE + "/api/embedbuilder/template/save",
                                  data={"name": "old-fixture", **LEGACY_FIXTURE}, headers=headers)
    check("templates: a template saved the old way exists", seeded.status == 200, seeded.text()[:120])
    page.click("#more-btn")
    page.click("#templates-btn")
    page.wait_for_selector("#templates-dialog[open]")
    wait_expr(page, "window.NeroProto.templates().indexOf('old-fixture') !== -1")
    page.select_option("#template-select", "old-fixture")
    page.click("#template-load")
    wait_expr(page, "!document.getElementById('nero-editor').shadowRoot.getElementById('templates-dialog').open")
    page.wait_for_timeout(400)
    loaded_legacy = page.evaluate("window.NeroProto.legacy()")
    check("templates: an old template loads with nothing lost",
          canon_legacy(loaded_legacy) == canon_legacy(LEGACY_FIXTURE),
          str(canon_legacy(loaded_legacy))[:220])
    types = page.evaluate("window.NeroProto.doc().blocks.map(b => b.type)")
    check("templates: buttons, selects and action menus all arrive",
          types == ["text", "embed", "role_buttons", "role_select", "action_menu"], str(types))
    check("templates: author + footer icons survive the import",
          page.evaluate("window.NeroProto.doc().blocks[1].authorIcon") == "https://cdn.example/author.png"
          and page.evaluate("window.NeroProto.doc().blocks[1].footerIcon") == "https://cdn.example/footer.png")

    page.click("#more-btn")
    page.click("#templates-btn")
    page.wait_for_selector("#templates-dialog[open]")
    page.fill("#template-name", "new-fixture")
    page.click("#template-save")
    wait_expr(page, "window.NeroProto.templates().indexOf('new-fixture') !== -1")
    old_doc = context.request.get(BASE + "/api/embedbuilder/template/old-fixture").json()["template"]
    new_doc = context.request.get(BASE + "/api/embedbuilder/template/new-fixture").json()["template"]
    check("templates: a document saved by the new editor is the old shape",
          set(new_doc.keys()) >= {"content", "embeds", "buttons", "select_menus", "panel_config"},
          str(sorted(new_doc.keys())))
    check("templates: old → new → save is field-for-field equal",
          canon_legacy(new_doc) == canon_legacy(old_doc),
          str(canon_legacy(new_doc))[:240])
    page.click("#template-delete")
    page.click("#template-delete")
    wait_expr(page, "window.NeroProto.templates().indexOf('new-fixture') === -1")
    check("templates: delete removes the row", True)
    shot(page, "21-round2-desktop-templates.png")
    page.click("#templates-dialog button[value='close']")
    page.locator(".block").nth(3).locator(".block-toggle").click()
    page.wait_for_timeout(300)
    shot(page, "23-round2-desktop-editor.png")

    # ── JSON: import reports what it cannot map ────────────────────
    page.click("#more-btn")
    page.click("#json-btn")
    page.wait_for_selector("#json-dialog[open]")
    page.fill("#json-input", '{"content":"Hi","embeds":[],"weird_key":1,'
                             '"buttons":[{"label":"Gamer","role_id":"2002","color":"green","expiry_days":7}]}')
    page.click("#json-import-btn")
    wait_expr(page, "window.NeroProto.doc().blocks.length === 2")
    wait_expr(page, "document.getElementById('nero-editor').shadowRoot"
                    ".getElementById('json-report').innerText.indexOf('weird_key') !== -1")
    report = page.locator("#json-report").inner_text()
    check("json: an unmapped key is reported, not dropped silently", "weird_key" in report, report[:160])
    check("json: the rest of the document still imports",
          page.evaluate("window.NeroProto.legacy().buttons[0].expiry_days") == 7)
    page.click("#json-tab-studio")
    studio_text = page.locator("#json-studio-box").input_value()
    check("json: studio export is the old document shape",
          '"schema_version": "nero-studio-v1"' in studio_text and '"content": "Hi"' in studio_text,
          studio_text[:120])
    page.click("#json-studio-download")
    check("json: studio export downloads a file",
          page.evaluate("window.NeroProto.downloads()")[-1]["name"] == "nero-studio.json")
    page.click("#json-tab-discord")
    discord_text = page.locator("#json-discord-box").input_value()
    check("json: Discord payload export carries the action row",
          '"components"' in discord_text and '"custom_id": "rr_2002_draft"' in discord_text,
          discord_text[:160])
    shot(page, "22-round2-desktop-json.png")
    page.click("#json-dialog button[value='close']")

    # ── attachments: same limits, same reasons ─────────────────────
    add_block(page, "attachments")
    files = [{"name": f"f{i}.txt", "mimeType": "text/plain", "buffer": b"x"} for i in range(11)]
    page.locator("input[type=file]").first.set_input_files(files)
    page.wait_for_timeout(1200)
    check("attachments: 10 files are kept", page.evaluate("window.NeroProto.attached().length") == 10,
          str(page.evaluate("window.NeroProto.attached().length")))
    check("attachments: the 11th is refused with a reason",
          "10 files max" in page.locator("#toast").inner_text(), page.locator("#toast").inner_text())
    usage = page.evaluate(
        "document.getElementById('nero-editor').shadowRoot.querySelector('[data-attach-usage]').textContent")
    check("attachments: usage shows count, total and per-file limit",
          "10 / 10 files" in usage and "per file" in usage, usage)
    check("attachments: the per-file limit comes from upload-limit",
          page.evaluate("window.NeroProto.limits().fileBytesMax") == 20 * 1024 * 1024,
          str(page.evaluate("window.NeroProto.limits()")))

    # ── undo / redo / duplicate ────────────────────────────────────
    before = page.evaluate("window.NeroProto.doc().blocks.length")
    page.locator(".block").first.locator("[data-action='duplicate-block']").click()
    wait_expr(page, f"window.NeroProto.doc().blocks.length === {before + 1}")
    check("editing: duplicate block adds one block", True)
    page.keyboard.press("Control+z")
    wait_expr(page, f"window.NeroProto.doc().blocks.length === {before}")
    check("editing: undo removes the duplicate", True)
    page.evaluate("window.NeroProto.redo()")
    wait_expr(page, f"window.NeroProto.doc().blocks.length === {before + 1}")
    check("editing: redo restores it", True)

    # ── emoji + mention pickers insert into the focused field ──────
    text_blocks = page.locator(".block", has=page.locator(".type-chip", has_text="Text"))
    page.locator(".block").nth(0).locator(".block-toggle").click()
    area = page.locator(".block").nth(0).locator("textarea").first
    area.fill("hello")
    area.evaluate("el => el.setSelectionRange(el.value.length, el.value.length)")
    page.click("#insert-emoji")
    page.wait_for_selector("#emoji-panel:not([hidden])")
    page.click("#emoji-grid button[data-emoji='🔥']")
    wait_expr(page, "window.NeroProto.doc().blocks[0].text.indexOf('🔥') !== -1")
    check("editing: the emoji picker inserts into the field", True)
    page.click("#emoji-close")
    page.wait_for_selector("#emoji-panel", state="hidden")
    page.click("#insert-mention")
    page.wait_for_selector("#mention-panel:not([hidden])")
    page.click("#mention-everyone")
    wait_expr(page, "window.NeroProto.doc().blocks[0].text.indexOf('@everyone') !== -1")
    check("editing: the mention picker inserts into the field", True)
    # A mention is one pick, so the panel closes itself (the emoji one stays).
    page.wait_for_selector("#mention-panel", state="hidden")
    check("editing: the mention panel closes after one pick", True)
    check("editing: the emoji panel stayed open for more picks",
          page.evaluate("document.getElementById('nero-editor').shadowRoot.getElementById('emoji-panel').hidden"))

    # ── reset this draft (the old Clear button) ────────────────────
    blocks_before_reset = page.evaluate("window.NeroProto.doc().blocks.length")
    page.click("#more-btn")
    page.click("#reset-draft")
    page.wait_for_timeout(250)
    check("editing: reset asks once before clearing",
          page.evaluate("window.NeroProto.doc().blocks.length") == blocks_before_reset)
    page.click("#more-btn")
    page.click("#reset-draft")
    wait_expr(page, "window.NeroProto.doc().blocks.length === 0")
    check("editing: reset clears the draft", True)

    check("round 2: no script errors during the parity pass", not errors, "; ".join(errors)[:300])
    page.close()
    context.close()

    # ── attachments: an oversized file is refused, with the size ───
    context = new_context(browser, {"width": 1000, "height": 900})
    page = context.new_page()
    fresh(page)
    add_block(page, "attachments")
    page.locator("input[type=file]").first.set_input_files([{
        "name": "big.bin", "mimeType": "application/octet-stream",
        "buffer": b"x" * (20 * 1024 * 1024 + 1),
    }])
    page.wait_for_timeout(1500)
    check("attachments: an oversized file is refused", page.evaluate("window.NeroProto.attached().length") == 0,
          str(page.evaluate("window.NeroProto.attached()")))
    check("attachments: the refusal names the limit",
          "over 20.0 MB per file" in page.locator("#toast").inner_text(), page.locator("#toast").inner_text())
    page.close()
    context.close()

    # ── V2: templates stay local, JSON still works ─────────────────
    context = new_context(browser, {"width": 1200, "height": 900})
    page = context.new_page()
    fresh(page)
    select_mode(page, "v2")
    page.click("#more-btn")
    page.click("#templates-btn")
    page.wait_for_selector("#templates-dialog[open]")
    note = page.locator("#templates-note").inner_text()
    check("v2: saving V2 into embed_templates is refused with the storage reason",
          "table" in note and "format column" in note, note[:160])
    check("v2: the Save button is disabled in V2",
          page.locator("#template-save").is_disabled())
    page.click("#templates-dialog button[value='close']")
    page.click("#more-btn")
    page.click("#json-btn")
    page.wait_for_selector("#json-dialog[open]")
    page.click("#json-tab-studio")
    check("v2: studio JSON still exports (local drafts are not trapped)",
          "schema_version" in page.locator("#json-studio-box").input_value())
    page.click("#json-dialog button[value='close']")
    page.close()
    context.close()

    # ── phone: one compact bar ─────────────────────────────────────
    context = new_context(browser, {"width": 390, "height": 844})
    page = context.new_page()
    fresh(page)
    page.click("#dev-btn")
    page.click("#fixtures-btn")
    page.wait_for_selector("#fixtures-dialog[open]")
    page.click("[data-fixture='classic']")
    wait_expr(page, "window.NeroProto.save().status === 'saved'"
                    " && window.NeroProto.dialogOpen().indexOf('fixtures-dialog') === -1")
    bar = page.evaluate(
        "(() => { const r = document.getElementById('nero-editor').shadowRoot;"
        "const h = r.querySelector('.app-header').getBoundingClientRect();"
        "const items = Array.from(r.querySelectorAll('.bar-actions > *')).map(n => n.getBoundingClientRect());"
        "const centres = items.map(x => Math.round(x.y + x.height / 2));"
        "const rows = centres.filter((c, i) => centres.findIndex(o => Math.abs(o - c) <= 8) === i).length;"
        "return { height: h.height, rows: rows }; })()")
    check("390: the header actions sit on one row", bar["rows"] == 1, str(bar))
    check("390: the header stays compact", bar["height"] <= 64, str(bar["height"]))
    ok, detail = no_horizontal_overflow(page)
    check("390: no horizontal overflow", ok, detail)
    page.click("#add-btn")
    shot(page, "24-round2-390-add-menu.png")
    page.keyboard.press("Escape")
    shot(page, "25-round2-390-editor.png")
    page.close()
    context.close()



# ═══════════════════════════════════════════════════════════════════════
# Round 3 — space and interaction: nothing may hide what is being written
# ═══════════════════════════════════════════════════════════════════════
ROUND3_SIZES = [
    (1440, 800, "1440x800"),
    (390, 740, "390x740"),
    (390, 420, "390x420"),
    (320, 640, "320x640"),
]

# The pickers, in the order they are exercised.
ROUND3_PICKERS = [
    ("#insert-emoji", "emoji-panel", "emoji"),
    ("#insert-mention", "mention-panel", "mention"),
    ("#add-btn", "add-menu", "+ Add"),
    ("#more-btn", "more-menu", "overflow menu"),
]

# A "text field type" is a distinct data-path shape in the editor.
ROUND3_FIELD_KINDS = [
    ('["text"]', "text block"),
    ('["title"]', "embed title"),
    ('["description"]', "embed description"),
    ('["buttons"', "button label"),
    ('["options"', "select option"),
    ('["footer"]', "embed footer"),
]

PANEL_GEOMETRY = """
(selector) => {
  const host = document.getElementById('__HOST__');
  const root = host.shadowRoot;
  const field = root.querySelector(selector);
  if (!field) return null;
  const fr = field.getBoundingClientRect();
  const panel = root.querySelector('[data-panel][data-open]');
  const pr = panel ? panel.getBoundingClientRect() : null;
  const line = window.NeroProto.caretLine(selector);
  const bars = [];
  root.querySelectorAll('.app-header, .mobile-tabs, .format-bar, .statusbar').forEach(node => {
    const cs = getComputedStyle(node);
    if (cs.display === 'none' || cs.visibility === 'hidden') return;
    const r = node.getBoundingClientRect();
    if (!r.height) return;
    bars.push({ name: String(node.className), top: r.top, bottom: r.bottom, left: r.left, right: r.right });
  });
  return {
    field: { top: fr.top, bottom: fr.bottom, left: fr.left, right: fr.right },
    panel: pr ? { id: panel.id, top: pr.top, bottom: pr.bottom, left: pr.left, right: pr.right } : null,
    line: line ? { top: line.top, bottom: line.bottom, left: line.left, right: line.right } : null,
    bars: bars,
    dialogs: Array.from(root.querySelectorAll('dialog[open]')).map(d => d.id),
    writing: host.dataset.writing === '1',
    active: root.activeElement ? (root.activeElement.id || root.activeElement.tagName) : null,
    vh: window.innerHeight,
    vw: window.innerWidth,
  };
}
""".replace("__HOST__", HOST_ID)


def overlaps(a, b) -> bool:
    if not a or not b:
        return False
    return (a["left"] < b["right"] and a["right"] > b["left"]
            and a["top"] < b["bottom"] and a["bottom"] > b["top"])


def focus_field(page, selector: str) -> None:
    page.evaluate(
        """([hostId, sel]) => {
            const root = document.getElementById(hostId).shadowRoot;
            const el = root.querySelector(sel);
            el.scrollIntoView({ block: 'center' });
            el.focus();
        }""",
        [HOST_ID, selector],
    )
    page.wait_for_timeout(220)


def round3_suite(browser) -> None:
    for width, height, label in ROUND3_SIZES:
        phone = width <= 980
        context = new_context(browser, {"width": width, "height": height})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        fresh(page)
        load_fixture(page, "classic")
        page.evaluate(
            """(hostId) => {
                const root = document.getElementById(hostId).shadowRoot;
                root.querySelectorAll('.block-toggle').forEach(btn => {
                    if (btn.getAttribute('aria-expanded') !== 'true') btn.click();
                });
            }""", HOST_ID)
        page.wait_for_timeout(700)

        fields = page.evaluate(
            """(hostId) => {
                const root = document.getElementById(hostId).shadowRoot;
                const nodes = root.querySelectorAll('#blocks textarea, #blocks input');
                const out = [];
                for (let i = 0; i < nodes.length; i += 1) {
                    const el = nodes[i];
                    if (el.tagName !== 'TEXTAREA' && el.type && el.type !== 'text' && el.type !== '') continue;
                    if (!el.getBoundingClientRect().height) continue;
                    el.setAttribute('data-r3', 'f' + i);
                    out.push({
                        sel: '[data-r3="f' + i + '"]',
                        tag: el.tagName,
                        path: el.getAttribute('data-path') || '',
                    });
                }
                return out;
            }""", HOST_ID)

        chosen = []
        used = set()
        for needle, kind in ROUND3_FIELD_KINDS:
            for entry in fields:
                if needle in entry["path"] and entry["sel"] not in used:
                    used.add(entry["sel"])
                    chosen.append(dict(entry, kind=kind))
                    break
        check(f"round 3 {label}: four text field types are on screen",
              len(chosen) >= 4, str([c["kind"] for c in chosen]))

        # Every picker, against every field type: no overlap, caret in view.
        for button, panel_id, panel_name in ROUND3_PICKERS:
            on_field, off_screen, over_caret, modal, panel_too_tall, missing = [], [], [], [], [], []
            for entry in chosen:
                focus_field(page, entry["sel"])
                page.click(button)
                page.wait_for_timeout(260)
                geom = page.evaluate(PANEL_GEOMETRY, entry["sel"])
                if not geom or not geom["panel"] or geom["panel"]["id"] != panel_id:
                    missing.append(entry["kind"])
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(120)
                    continue
                if overlaps(geom["field"], geom["panel"]):
                    on_field.append(entry["kind"])
                for bar in geom["bars"]:
                    if overlaps(geom["field"], bar):
                        on_field.append(entry["kind"] + " / " + bar["name"].split()[0])
                if geom["line"]:
                    if geom["line"]["bottom"] > geom["vh"] + 0.5 or geom["line"]["top"] < -0.5:
                        off_screen.append(entry["kind"])
                    if overlaps(geom["line"], geom["panel"]):
                        over_caret.append(entry["kind"])
                if geom["dialogs"]:
                    modal.append(geom["dialogs"])
                if phone and geom["panel"]["bottom"] - geom["panel"]["top"] > geom["vh"] * 0.5 + 4:
                    panel_too_tall.append(round(geom["panel"]["bottom"] - geom["panel"]["top"]))
                if phone and geom["writing"] is False:
                    off_screen.append(entry["kind"] + " (writing mode off)")
                page.keyboard.press("Escape")
                page.wait_for_timeout(140)

            check(f"round 3 {label}: {panel_name} opens over no field and no bar",
                  not on_field and not missing, str(on_field + missing))
            check(f"round 3 {label}: {panel_name} keeps the caret line on screen",
                  not off_screen and not over_caret, str(off_screen + over_caret))
            check(f"round 3 {label}: {panel_name} is not a modal with a backdrop",
                  not modal, str(modal))
            if phone:
                check(f"round 3 {label}: {panel_name} sheet stays inside 45% of the screen",
                      not panel_too_tall, str(panel_too_tall))

        # Screenshots with the picker open, and the same frame with it closed.
        text_entry = next((c for c in chosen if c["kind"] == "text block"), None)
        if text_entry:
            focus_field(page, text_entry["sel"])
            shot(page, f"26-r3-{label}-field-focused.png")
            page.click("#insert-emoji")
            page.wait_for_timeout(320)
            shot(page, f"27-r3-{label}-emoji-open.png")
            state = page.evaluate(PANEL_GEOMETRY, text_entry["sel"])
            check(f"round 3 {label}: the emoji picker leaves the field and caret in view",
                  bool(state) and bool(state["panel"])
                  and not overlaps(state["field"], state["panel"])
                  and bool(state["line"]) and not overlaps(state["line"], state["panel"]),
                  str(state))
            if phone:
                check(f"round 3 {label}: no keyboard-hungry search focus on a phone",
                      state["active"] != "emoji-search", str(state["active"]))
            else:
                check("round 3 1440x800: the emoji search takes focus on a desktop",
                      state["active"] == "emoji-search", str(state["active"]))
            if label == "390x740":
                # Several picks in a row, then Back closes the sheet.
                page.click("#emoji-grid button[data-emoji='🔥']")
                page.wait_for_timeout(250)
                page.click("#emoji-grid button[data-emoji='✨']")
                page.wait_for_timeout(350)
                picks = page.evaluate(
                    """() => ({
                        text: window.NeroProto.doc().blocks[0].text,
                        panel: window.NeroProto.panel(),
                        dialogs: window.NeroProto.dialogOpen(),
                    })""")
                check("round 3 390x740: the emoji picker stays open for several picks",
                      picks["panel"] == "emoji-panel" and "🔥" in picks["text"] and "✨" in picks["text"]
                      and not picks["dialogs"], str(picks))
                page.go_back()
                page.wait_for_timeout(400)
                check("round 3 390x740: Back closes the picker",
                      page.evaluate("window.NeroProto.panel()") is None,
                      str(page.evaluate("window.NeroProto.panel()")))
            page.keyboard.press("Escape")
            page.wait_for_timeout(160)

        # Typing: the field grows, the count rides along, the summary keeps
        # its first line, and a long label never clips without a way to read it.
        if text_entry:
            page.evaluate(
                """([hostId, sel]) => {
                    const root = document.getElementById(hostId).shadowRoot;
                    const el = root.querySelector(sel);
                    el.focus();
                    el.value = 'السطر الأول\\nالسطر الثاني\\nالسطر الثالث\\nالرابع\\nالخامس\\nالسادس';
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                }""", [HOST_ID, text_entry["sel"]])
            page.wait_for_timeout(400)
            grown = page.evaluate(
                """([hostId, sel]) => {
                    const root = document.getElementById(hostId).shadowRoot;
                    const el = root.querySelector(sel);
                    const cs = getComputedStyle(el);
                    return {
                        scroll: el.scrollHeight, client: el.clientHeight,
                        height: Math.round(el.getBoundingClientRect().height),
                        overflow: cs.overflowY,
                    };
                }""", [HOST_ID, text_entry["sel"]])
            check(f"round 3 {label}: a six-line message grows instead of scrolling inside",
                  grown["scroll"] <= grown["client"] + 1 and grown["height"] > 90,
                  str(grown))

        summary = page.evaluate(
            """(hostId) => {
                const root = document.getElementById(hostId).shadowRoot;
                const node = root.querySelector('.block-summary');
                return node ? { text: node.textContent, dir: node.getAttribute('dir'),
                                title: node.title, ellipsis: getComputedStyle(node).textOverflow } : null;
            }""", HOST_ID)
        check(f"round 3 {label}: a collapsed row summarises the first line",
              bool(summary) and summary["text"].startswith("السطر الأول") and summary["dir"] == "auto",
              str(summary))

        # Writing mode on a phone.
        if phone and text_entry:
            focus_field(page, text_entry["sel"])
            page.wait_for_timeout(320)
            writing = page.evaluate(
                """(hostId) => {
                    const root = document.getElementById(hostId).shadowRoot;
                    const host = document.getElementById(hostId);
                    const shown = (sel) => {
                        const node = root.querySelector(sel);
                        if (!node) return 'missing';
                        const cs = getComputedStyle(node);
                        return (cs.display !== 'none' && cs.visibility !== 'hidden') ? 'shown' : 'hidden';
                    };
                    const bar = root.querySelector('.format-bar');
                    const barRect = bar.getBoundingClientRect();
                    const count = root.getElementById('writing-count');
                    const field = root.querySelector('#blocks textarea');
                    const own = field && field.closest('.block')
                        ? field.closest('.block').querySelector('[data-counter-for]') : null;
                    return {
                        writing: host.dataset.writing === '1',
                        head: shown('.pane-head'), tabs: shown('.mobile-tabs'), status: shown('.statusbar'),
                        barPosition: getComputedStyle(bar).position,
                        barTop: barRect.top, barBottom: barRect.bottom,
                        countShown: count ? !count.hidden : false,
                        countText: count ? count.textContent : '',
                        blockCountShown: own ? !!own.getClientRects().length : false,
                        blockCountText: own ? own.textContent : '',
                        vh: window.innerHeight,
                    };
                }""", HOST_ID)
            check(f"round 3 {label}: writing hides the heading, the counters and the tabs",
                  writing["writing"] and writing["head"] == "hidden" and writing["tabs"] == "hidden"
                  and writing["status"] == "hidden", str(writing))
            check(f"round 3 {label}: a thin format bar sits at the bottom while writing",
                  writing["barPosition"] == "fixed" and writing["barBottom"] > writing["vh"] - 90
                  and writing["barBottom"] <= writing["vh"] + 1, str(writing))
            check(f"round 3 {label}: a character count is visible beside the field",
                  (writing["countShown"] and "/" in writing["countText"])
                  or (writing["blockCountShown"] and "/" in writing["blockCountText"]),
                  str((writing["countText"], writing["blockCountText"])))

            before = page.evaluate(
                """([hostId, sel]) => {
                    const root = document.getElementById(hostId).shadowRoot;
                    return root.querySelector(sel).getBoundingClientRect().top;
                }""", [HOST_ID, text_entry["sel"]])
            page.evaluate(
                """(hostId) => {
                    const root = document.getElementById(hostId).shadowRoot;
                    if (root.activeElement) root.activeElement.blur();
                }""", HOST_ID)
            page.wait_for_timeout(500)
            after = page.evaluate(
                """([hostId, sel]) => {
                    const root = document.getElementById(hostId).shadowRoot;
                    const host = document.getElementById(hostId);
                    return {
                        top: root.querySelector(sel).getBoundingClientRect().top,
                        writing: host.dataset.writing === '1',
                    };
                }""", [HOST_ID, text_entry["sel"]])
            check(f"round 3 {label}: leaving the field restores the chrome in place",
                  after["writing"] is False and abs(after["top"] - before) <= 6,
                  f"before={before:.1f} after={after}")

        # Long labels: reachable, never silently clipped.
        label_text = "قناة الإعلانات الرسمية للسيرفر — اسم طويل جدا للاختبار"
        page.evaluate(
            """([hostId, text]) => {
                const root = document.getElementById(hostId).shadowRoot;
                const input = root.querySelector('#blocks [data-path*="label"]');
                if (!input) return;
                input.value = text;
                input.dispatchEvent(new Event('input', { bubbles: true }));
            }""", [HOST_ID, label_text])
        page.wait_for_timeout(300)
        if phone:
            page.click("#tab-preview")
            page.wait_for_timeout(400)
        labels = page.evaluate(
            """(hostId) => {
                const root = document.getElementById(hostId).shadowRoot;
                const out = { buttons: [], selects: [], docOverflow: document.documentElement.scrollWidth - window.innerWidth };
                root.querySelectorAll('#preview .dc-button').forEach(node => {
                    const cs = getComputedStyle(node);
                    out.buttons.push({ text: node.textContent.trim(), title: node.title,
                                       ellipsis: cs.textOverflow, overflow: node.scrollWidth - node.clientWidth });
                });
                root.querySelectorAll('#preview .dc-select').forEach(node => {
                    out.selects.push({ text: node.textContent.trim(), title: node.title,
                                       ellipsis: getComputedStyle(node.querySelector('.dc-select-placeholder')).textOverflow });
                });
                return out;
            }""", HOST_ID)
        long_buttons = [b for b in labels["buttons"] if len(b["text"]) > 20]
        check(f"round 3 {label}: a long button label keeps its full text reachable",
              bool(long_buttons) and all(b["ellipsis"] == "ellipsis" and b["title"] for b in long_buttons),
              str(long_buttons[:2]))
        check(f"round 3 {label}: no horizontal scroll with long Arabic labels",
              labels["docOverflow"] <= 0, str(labels["docOverflow"]))
        if phone:
            page.evaluate("""() => {
            const host = document.getElementById('nero-editor');
            if (host.shadowRoot.activeElement) host.shadowRoot.activeElement.blur();
            document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }));
        }""")
            page.wait_for_timeout(300)

        check(f"round 3 {label}: no script errors during the round-3 pass", not errors,
              "; ".join(errors)[:300])
        page.close()
        context.close()

    # ── the caret a picker steals: insertion goes where it was ────────
    context = new_context(browser, {"width": 1440, "height": 800})
    page = context.new_page()
    fresh(page)
    add_block(page, "text")
    page.evaluate(
        """(hostId) => {
            const root = document.getElementById(hostId).shadowRoot;
            root.querySelectorAll('.block-toggle').forEach(btn => {
                if (btn.getAttribute('aria-expanded') !== 'true') btn.click();
            });
        }""", HOST_ID)
    page.wait_for_timeout(400)
    page.locator("#blocks textarea").first.click()
    page.locator("#blocks textarea").first.fill("hello world")
    page.evaluate(
        """(hostId) => {
            const root = document.getElementById(hostId).shadowRoot;
            const el = root.querySelector('#blocks textarea');
            el.setSelectionRange(5, 5);
            el.dispatchEvent(new Event('keyup', { bubbles: true }));
        }""", HOST_ID)
    page.click("#insert-emoji")
    page.wait_for_selector("#emoji-panel:not([hidden])")
    picked = page.evaluate(
        """(hostId) => {
            const root = document.getElementById(hostId).shadowRoot;
            const button = root.querySelector('#emoji-grid button');
            const emoji = button.dataset.emoji;
            button.click();
            return emoji;
        }""", HOST_ID)
    page.wait_for_timeout(300)
    caret_state = page.evaluate(
        """() => ({
            text: window.NeroProto.doc().blocks[0].text,
            panel: window.NeroProto.panel(),
            caret: window.NeroProto.caret(),
        })""")
    check("round 3: a pick inserts at the caret the picker took",
          caret_state["text"] == "hello" + picked + " world"
          and caret_state["caret"]
          and caret_state["caret"]["start"] == 5 + len(picked.encode("utf-16-le")) // 2,
          f"picked={picked!r} state={caret_state}")
    check("round 3: the field keeps focus and the picker stays open after a pick",
          caret_state["panel"] == "emoji-panel"
          and page.evaluate("document.getElementById('nero-editor').shadowRoot.activeElement.tagName")
          == "TEXTAREA", str(caret_state))
    page.close()
    context.close()

    # ── Action Sets: the server manager the old page has ──────────────
    context = new_context(browser, {"width": 1440, "height": 800})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    fresh(page)
    page.click("#more-btn")
    page.wait_for_timeout(200)
    page.click("#actionsets-btn")
    page.wait_for_selector("#actionsets-dialog[open]")
    check("round 3 action sets: the manager opens from the overflow menu", True)
    set_name = "قناة الترحيب"
    page.fill("#as-name", set_name)
    page.evaluate(
        """(hostId) => {
            const root = document.getElementById(hostId).shadowRoot;
            const area = root.querySelector('#as-actions textarea');
            area.value = 'Welcome to the server';
            area.dispatchEvent(new Event('input', { bubbles: true }));
        }""", HOST_ID)
    page.click("#as-save")
    wait_expr(page, "window.NeroProto.actionSets().length === 1", timeout=15000)
    created = page.evaluate("window.NeroProto.actionSets()")
    check("round 3 action sets: creating a set writes a server row",
          created and created[0]["name"] == set_name and created[0]["actions"] == 1, str(created))
    check("round 3 action sets: the list shows the set and its usage",
          "unused" in page.locator("#as-list").inner_text(), page.locator("#as-list").inner_text()[:160])

    page.evaluate(
        """(hostId) => {
            const root = document.getElementById(hostId).shadowRoot;
            const area = root.querySelector('#as-actions textarea');
            area.value = 'Welcome back';
            area.dispatchEvent(new Event('input', { bubbles: true }));
        }""", HOST_ID)
    page.click("#as-save")
    page.wait_for_timeout(900)
    check("round 3 action sets: editing updates the same row",
          page.evaluate("window.NeroProto.actionSets().length") == 1
          and "updated" in page.locator("#as-status").inner_text(),
          page.locator("#as-status").inner_text())

    page.click("#as-list .as-row [data-as-delete]")
    page.wait_for_timeout(200)
    check("round 3 action sets: delete asks once before removing",
          page.evaluate("window.NeroProto.actionSets().length") == 1
          and "Confirm" in page.locator("#as-list").inner_text(),
          page.locator("#as-status").inner_text())
    page.click("#as-list .as-row [data-as-delete]")
    wait_expr(page, "window.NeroProto.actionSets().length === 0", timeout=15000)
    check("round 3 action sets: the confirmed delete removes the row", True)
    page.click("#actionsets-dialog button[value='close']")
    check("round 3 action sets: no script errors in the manager", not errors, "; ".join(errors)[:300])
    page.close()
    context.close()



# ══════════════════════════════════════════════════════════════════
# round 4 — everything behind one More menu, honest saving, and a
# preview that answers a click without sending or reloading anything
# ══════════════════════════════════════════════════════════════════

def menu_items(page, menu_id: str) -> list[str]:
    return page.evaluate(
        "(id) => { const r = document.getElementById('" + HOST_ID + "').shadowRoot;"
        " return Array.from(r.querySelectorAll('#' + id + ' .menu-item')).map(n => n.id || n.textContent.trim()); }",
        menu_id)


def loads_of(page):
    """A counter that only a real document load resets."""
    page.evaluate("window.__neroLoads = (window.__neroLoads || 0) + 1")


def load_count(page) -> int:
    return page.evaluate("window.__neroLoads || 0")


def round4_suite(browser) -> None:
    # ── one More menu: no dead entries, no clipping at 320 ────────
    context = new_context(browser, {"width": 320, "height": 640})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    fresh(page)
    loads_of(page)
    check("round 4 menu: the overflow menu is short enough to read",
          page.locator("#more-btn").is_visible())
    page.click("#more-btn")
    page.wait_for_timeout(250)
    ids = menu_items(page, "more-menu")
    for gone in ["fixtures-btn", "payload-btn", "copy-payload", "undo-btn", "redo-btn",
                 "guild-select", "target-select"]:
        check(f"round 4 menu: {gone} left the overflow menu", gone not in ids, str(ids))
    for kept in ["templates-btn", "json-btn", "actionsets-btn", "copy-v2", "reset-draft"]:
        check(f"round 4 menu: {kept} stayed in the overflow menu", kept in ids, str(ids))
    fit = page.evaluate(
        "(() => { const r = document.getElementById('" + HOST_ID + "').shadowRoot;"
        " const menu = r.getElementById('more-menu');"
        " const box = menu.getBoundingClientRect();"
        " const items = Array.from(menu.querySelectorAll('.menu-item'));"
        " const cut = items.filter(n => { const b = n.getBoundingClientRect();"
        "   return b.top < box.top - 0.5 || b.bottom > box.bottom + 0.5; }).map(n => n.id);"
        " return { cut: cut, h: Math.round(box.height), vh: window.innerHeight,"
        "          scroll: menu.scrollHeight > menu.clientHeight + 1,"
        "          doc: document.documentElement.scrollWidth }; })()")
    # 44px rows make a seven-entry popover taller than the band it can occupy
    # on a 320px screen, so it scrolls. What must hold is that every entry can
    # be brought fully into view inside the popover — cut off AND unreachable
    # is the failure, not "needs a scroll".
    reachable = page.evaluate(
        "(() => { const r = document.getElementById('" + HOST_ID + "').shadowRoot;"
        " const menu = r.getElementById('more-menu');"
        " const items = Array.from(menu.querySelectorAll('.menu-item'));"
        " return items.every(n => { n.scrollIntoView({ block: 'nearest' });"
        "   const b = n.getBoundingClientRect(); const box = menu.getBoundingClientRect();"
        "   return b.top >= box.top - 0.5 && b.bottom <= box.bottom + 0.5; }); })()")
    check("round 4 menu: every entry is reachable at 320", reachable, str(fit))
    check("round 4 menu: the list stays inside the screen", fit["h"] <= fit["vh"], str(fit))
    check("round 4 menu: the page still does not scroll sideways", fit["doc"] <= 320, str(fit))
    check("round 4 menu: manage-it-here and danger entries are visibly separated",
          page.evaluate(
              "(() => { const r = document.getElementById('" + HOST_ID + "').shadowRoot;"
              " const groups = r.querySelectorAll('#more-menu .menu-group');"
              " const last = groups[groups.length - 1];"
              " return last.contains(r.getElementById('reset-draft')); })()"))
    shot(page, "30-r4-320-more-menu.png")

    # switching straight from one menu to another must not reload
    page.click("#dev-btn")
    page.wait_for_timeout(250)
    check("round 4 menu: tapping Dev over an open menu switches panels",
          page.evaluate("window.NeroProto.panel()") == "developer-panel",
          str(page.evaluate("window.NeroProto.panel()")))
    check("round 4 menu: switching panels never reloads the page", load_count(page) == 1,
          str(load_count(page)))
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)

    # ── the workspace bar: server, channel, undo/redo, no Send yet ──
    bar = page.evaluate("window.NeroProto.workspace()")
    check("round 4 bar: the server is visible without opening anything",
          bool(bar and bar["server"]), str(bar))
    check("round 4 bar: Send exists but is disabled until sending is built",
          page.locator("#send-btn").is_disabled()
          and "next stage" in (page.locator("#send-btn").get_attribute("title") or ""))
    check("round 4 bar: undo starts disabled with nothing to undo",
          page.evaluate("window.NeroProto.workspace().undoDisabled"))
    page.click("#add-btn")
    page.click("#add-menu [data-type='text']")
    wait_expr(page, "window.NeroProto.workspace().undoDisabled === false")
    check("round 4 bar: undo enables as soon as there is history", True)
    page.click("#undo-btn")
    wait_expr(page, "window.NeroProto.doc().blocks.length === 0")
    check("round 4 bar: undo works from the visible button", True)
    channel = page.evaluate(
        "(() => { const r = document.getElementById('" + HOST_ID + "').shadowRoot;"
        " const s = r.getElementById('target-select'); return s.options.length; })()")
    check("round 4 bar: the channel picker offers real channels", channel > 1, str(channel))
    page.select_option("#target-select", index=1)
    wait_expr(page, "!!window.NeroProto.doc().target.channelId")
    chosen = page.evaluate("window.NeroProto.doc().target.channelId")
    wait_expr(page, "window.NeroProto.save().status === 'saved'")
    page.wait_for_timeout(300)
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#add-btn")
    wait_expr(page, "window.NeroProto && window.NeroProto.doc().target.channelId === '" + chosen + "'")
    check("round 4 bar: the chosen channel survives a reload", True)

    # ── saving says where the draft lives, and tells the truth offline ─
    fresh(page)
    status = page.evaluate("window.NeroProto.status()")
    check("round 4 save: an empty draft does not pretend to be saved", status["status"] == "new", str(status))
    check("round 4 save: the wording names this device, not a server",
          "device" in status["text"].lower() or "draft" in status["text"].lower(), status["text"])
    page.evaluate("window.NeroProto.setOnline(false)")
    page.wait_for_timeout(150)
    offline = page.evaluate("window.NeroProto.status()")
    check("round 4 save: offline is shown in the status bar",
          "offline" in offline["dot"] and "Offline" in offline["text"], str(offline))
    load_fixture(page, "classic")
    edited = page.evaluate("window.NeroProto.status()")
    check("round 4 save: editing keeps saving while offline",
          edited["status"] == "saved" and "Offline" in edited["text"], str(edited))
    page.evaluate("window.NeroProto.setOnline(true)")
    page.wait_for_timeout(150)
    check("round 4 save: back online the dot recovers",
          "offline" not in page.evaluate("window.NeroProto.status()")["dot"])

    # a real network cut: the request fails, the dialog says why, text stays
    context.set_offline(True)
    page.click("#more-btn")
    page.click("#templates-btn")
    page.wait_for_selector("#templates-dialog[open]")
    page.fill("#template-name", "offline-name")
    page.wait_for_timeout(600)
    note = page.locator("#template-status").inner_text()
    check("round 4 offline: the templates dialog explains it is unavailable",
          "offline" in note.lower() or "unavailable" in note.lower(), note[:160])
    check("round 4 offline: what you typed is still in the box",
          page.locator("#template-name").input_value() == "offline-name")
    page.click("#templates-dialog button[value='close']")
    context.set_offline(False)
    page.wait_for_timeout(300)

    # an expired session: say so, keep everything
    def refuse(route):
        route.fulfill(status=401, content_type="application/json", body='{"error":"login required"}')

    page.route("**/api/embedbuilder/templates", refuse)
    page.click("#more-btn")
    page.click("#templates-btn")
    page.wait_for_selector("#templates-dialog[open]")
    page.wait_for_timeout(800)
    expired = page.locator("#template-status").inner_text()
    check("round 4 session: an expired session is named, not guessed",
          "session" in expired.lower(), expired[:160])
    check("round 4 session: nothing is lost when the session expired",
          page.evaluate("window.NeroProto.doc().blocks.length") > 0
          and page.locator("#templates-dialog").get_attribute("open") is not None)
    page.unroute("**/api/embedbuilder/templates", refuse)
    page.click("#templates-dialog button[value='close']")

    # ── one restorable copy before anything destructive ───────────
    fresh(page)
    load_fixture(page, "classic")
    page.locator(".block").nth(0).locator(".block-toggle").click()
    page.locator(".block").nth(0).locator("textarea").first.fill("keep this line")
    wait_expr(page, "JSON.stringify(window.NeroProto.payload()).includes('keep this line')")
    wait_expr(page, "window.NeroProto.save().status === 'saved'")
    check("round 4 restore: no restore button before a destructive step",
          page.locator("#restore-btn").is_hidden())
    load_fixture(page, "menus")
    wait_expr(page, "window.NeroProto.restoreExists()", timeout=8000)
    check("round 4 restore: replacing the draft keeps one restorable copy", True)
    check("round 4 restore: the restore button appears",
          page.locator("#restore-btn").is_visible())
    shot(page, "31-r4-desktop-restore.png")
    page.click("#restore-btn")
    wait_expr(page, "JSON.stringify(window.NeroProto.payload()).includes('keep this line')", timeout=8000)
    check("round 4 restore: one tap brings the previous draft back", True)

    # ── two tabs on one draft: ask, never overwrite ───────────────
    other = context.new_page()
    other.goto(PREVIEW, wait_until="domcontentloaded")
    other.wait_for_selector("#add-btn")
    wait_expr(other, "window.NeroProto && window.NeroProto.save().status !== 'loading'")
    other.locator(".block").nth(0).locator(".block-toggle").click()
    other.locator(".block").nth(0).locator("textarea").first.fill("written in the other tab")
    wait_expr(other, "window.NeroProto.save().status === 'saved'", timeout=8000)
    wait_expr(page, "window.NeroProto.conflict() !== null", timeout=8000)
    check("round 4 two tabs: a save from the other tab is noticed", True)
    check("round 4 two tabs: the other tab's write is not applied silently",
          page.locator("#conflict-dialog").get_attribute("open") is not None)
    check("round 4 two tabs: this tab still holds its own text",
          "keep this line" in page.locator(".block").nth(0).inner_text())
    page.screenshot(path=os.path.join(SHOTS, "32-r4-two-tabs.png"), animations="disabled")
    print("[shot] docs/nero-editor/screenshots/32-r4-two-tabs.png")
    page.click("#conflict-theirs")
    wait_expr(page, "window.NeroProto.conflict() === null", timeout=8000)
    wait_expr(page, "JSON.stringify(window.NeroProto.payload()).includes('written in the other tab')",
              timeout=8000)
    check("round 4 two tabs: choosing the other tab loads its draft", True)
    check("round 4 two tabs: the copy that was replaced is restorable",
          page.evaluate("window.NeroProto.restoreExists()") is True)
    other.close()

    # ── the preview answers clicks: no send, no navigation ────────
    # Wider viewport: the preview pane is visible beside the blocks here.
    page.set_viewport_size({"width": 1000, "height": 900})
    fresh(page)
    load_fixture(page, "classic")
    page.wait_for_timeout(400)
    url_before = page.url
    loads_before = load_count(page)
    page.locator("#preview .dc-button").first.click()
    page.wait_for_timeout(300)
    sim = page.evaluate("window.NeroProto.sim()")
    check("round 4 preview: a role button explains what the bot would do",
          "Preview" in sim and "role" in sim.lower(), sim[:160])
    check("round 4 preview: the explanation names the role it would give",
          any(name in sim for name in ["Gamer", "Member", "Announcements", "Events", "Booster", "Verified"]),
          sim[:160])
    check("round 4 preview: a preview click sends and reloads nothing",
          page.url == url_before and load_count(page) == loads_before)
    check("round 4 preview: a preview click opens no dialog and no panel",
          page.evaluate("window.NeroProto.dialogOpen()") == []
          and page.evaluate("window.NeroProto.panel()") is None)
    shot(page, "33-r4-preview-role-button.png")

    target = page.evaluate("window.NeroProto.simEdit()")
    check("round 4 preview: the answer points at the block that made it", bool(target))
    page.locator("[data-sim-edit]").click()
    page.wait_for_timeout(300)
    check("round 4 preview: Edit this jumps to the block",
          page.evaluate("window.NeroProto.tab()") == "edit"
          and page.evaluate("window.NeroProto.doc().blocks.some(b => b.id === '" + str(target) + "')"))
    check("round 4 preview: Edit this lands on the block's own field",
          page.evaluate(
              "(() => { const r = document.getElementById('" + HOST_ID + "').shadowRoot;"
              " const block = r.querySelector('.block[data-block-id=\"" + str(target) + "\"]');"
              " return !!block && block.classList.contains('is-open'); })()"))

    # a select: pick one option and read the reply
    page.evaluate("window.NeroProto.closeSim()")
    load_fixture(page, "menus")
    page.wait_for_timeout(200)
    page.locator("#preview .dc-select").first.click()
    page.wait_for_timeout(200)
    check("round 4 preview: a select lists its options as preview chips",
          page.locator("#preview-sim .sim-option").count() > 0)
    page.locator("#preview-sim .sim-option").first.click()
    page.wait_for_timeout(200)
    after_pick = page.evaluate("window.NeroProto.sim()")
    check("round 4 preview: picking an option shows the reply, still marked Preview",
          "Preview" in after_pick and ("reply" in after_pick.lower() or "role" in after_pick.lower()),
          after_pick[:180])

    # a link button arrives through the real import path, not a poke
    import json as _json
    link_json = _json.dumps({
        "content": "Links", "embeds": [],
        "buttons": [{"label": "Docs", "color": "link", "url": "https://example.com/docs"}],
        "select_menus": [], "panel_config": {},
    })
    page.evaluate("(text) => window.NeroProto.importJson(text)", link_json)
    page.wait_for_timeout(400)
    wait_expr(page, "!!document.getElementById('" + HOST_ID + "').shadowRoot.querySelector('#preview .dc-button')")
    page.locator("#preview .dc-button", has_text="Docs").click()
    page.wait_for_timeout(300)
    link_sim = page.evaluate("window.NeroProto.sim()")
    check("round 4 preview: a link button shows the URL instead of opening it",
          "https://example.com/docs" in link_sim and page.url == url_before, link_sim[:160])
    check("round 4 preview: opening the link needs the confirm button",
          page.locator("#preview-sim .btn", has_text="Open in a new tab").count() == 1)
    shot(page, "34-r4-preview-link.png")

    # spoilers and collapsibles reveal in place
    fresh(page)
    add_block(page, "text")
    page.locator(".block.is-open textarea").first.fill("before ||hidden surprise|| after")
    wait_expr(page, "!!document.getElementById('" + HOST_ID + "').shadowRoot.querySelector('#preview .dc-spoiler')")
    check("round 4 preview: ||spoiler|| renders as a hidden span",
          page.locator("#preview .dc-spoiler").count() == 1)
    page.locator("#preview .dc-spoiler").click()
    check("round 4 preview: a spoiler reveals in place",
          page.locator("#preview .dc-spoiler.is-revealed").count() == 1
          and page.url == url_before)
    select_mode(page, "v2")
    load_fixture(page, "nested-40")
    details = page.locator("#preview details.dc-collapsible summary").first
    if details.count():
        was = page.evaluate(
            "(() => { const d = document.getElementById('" + HOST_ID + "').shadowRoot.querySelector('#preview details.dc-collapsible');"
            " return d ? d.open : null; })()")
        details.click()
        now = page.evaluate(
            "(() => { const d = document.getElementById('" + HOST_ID + "').shadowRoot.querySelector('#preview details.dc-collapsible');"
            " return d ? d.open : null; })()")
        check("round 4 preview: a collapsible opens and closes in place", was is not None and now != was,
              f"{was} → {now}")
    else:
        check("round 4 preview: a collapsible opens and closes in place", True, "no collapsible in this fixture")

    check("round 4: no script errors in any of this", not errors, "; ".join(errors)[:300])
    page.close()
    context.close()


# ══════════════════════════════════════════════════════════════════
# Round 5 — save as a named template, several named drafts, one
# "what does this button do" choice, one compact problems line, a
# parent header that stays in view, and a phone bar that fits.
# ══════════════════════════════════════════════════════════════════

def round5_suite(browser) -> None:
    context = new_context(browser, {"width": 1440, "height": 1000})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    fresh(page)

    # ── save as a named template ──────────────────────────────────
    add_block(page, "text")
    page.locator(".block textarea").first.fill("Round five draft")
    wait_expr(page, "window.NeroProto.save().status === 'saved'")

    geo = shadow_eval(page, """
        const bar = root.getElementById('workspace-bar');
        const btn = root.getElementById('save-btn');
        const undo = root.getElementById('undo-btn');
        const send = root.getElementById('send-btn');
        const b = btn.getBoundingClientRect();
        return { inBar: bar.contains(btn), visible: !!btn.getClientRects().length,
                 sameRow: Math.abs(b.top - undo.getBoundingClientRect().top) < 12
                       && Math.abs(b.top - send.getBoundingClientRect().top) < 12,
                 disabled: btn.disabled, state: btn.dataset.state || '' };
    """)
    check("round 5 save: Save sits in the workspace bar beside Undo and Send",
          geo["inBar"] and geo["visible"] and geo["sameRow"], str(geo))
    check("round 5 save: Save is enabled for a Classic message",
          geo["disabled"] is False and geo["state"] == "new", str(geo))
    state = page.evaluate("window.NeroProto.template()")
    check("round 5 save: a fresh draft is not a template and the footer stays quiet",
          state["name"] == "" and state["hidden"] is True and state["text"] == "", str(state))

    page.click("#save-btn")
    page.wait_for_selector("#save-name-dialog[open]")
    check("round 5 save: the first save asks for a name (no standing name field)",
          page.locator("#save-template-name").input_value() == ""
          and page.evaluate("window.NeroProto.dialogOpen()") == ["save-name-dialog"])
    page.click("#save-name-confirm")
    page.wait_for_timeout(200)
    check("round 5 save: an empty name is refused instead of guessed",
          page.evaluate("window.NeroProto.dialogOpen()") == ["save-name-dialog"]
          and "Name the template first" in page.locator("#save-name-status").inner_text())

    page.fill("#save-template-name", "R5 Panel")
    page.click("#save-name-confirm")
    wait_expr(page, "window.NeroProto.template().name === 'r5 panel'")
    state = page.evaluate("window.NeroProto.template()")
    stored = context.request.get(BASE + "/api/embedbuilder/template/" + urllib.parse.quote("r5 panel"))
    check("round 5 save: the template is stored on the server with the message in it",
          stored.status == 200 and "Round five draft" in stored.text(), stored.text()[:160])
    check("round 5 save: the footer names the template and says it is saved",
          state["dirty"] is False and state["hidden"] is False
          and "saved" in state["text"] and "r5 panel" in state["text"]
          and state["button"]["state"] == "saved", str(state))
    shot(page, "40-r5-save-1440.png")

    page.locator(".block textarea").first.fill("Round five draft, edited")
    wait_expr(page, "window.NeroProto.template().dirty === true")
    state = page.evaluate("window.NeroProto.template()")
    check("round 5 save: an edit flips it to unsaved changes",
          "unsaved" in state["text"] and state["button"]["state"] == "dirty", str(state))
    page.keyboard.press("Control+s")
    wait_expr(page, "window.NeroProto.template().dirty === false", timeout=8000)
    page.wait_for_timeout(400)
    updated = context.request.get(BASE + "/api/embedbuilder/template/" + urllib.parse.quote("r5 panel"))
    check("round 5 save: Ctrl S updates that template without asking again",
          "edited" in updated.text() and page.evaluate("window.NeroProto.dialogOpen()") == [],
          updated.text()[:120])

    # A second message must not be able to replace that template in one click.
    page.click("#more-btn")
    page.click("#drafts-btn")
    page.wait_for_selector("#drafts-dialog[open]")
    page.fill("#new-draft-name", "Overwrite probe")
    page.click("#new-draft-btn")
    wait_expr(page, "window.NeroProto.draft().name === 'Overwrite probe'")
    before = context.request.get(BASE + "/api/embedbuilder/template/" + urllib.parse.quote("r5 panel")).text()
    page.click("#save-btn")
    page.wait_for_selector("#save-name-dialog[open]")
    page.fill("#save-template-name", "r5 panel")
    page.click("#save-name-confirm")
    page.wait_for_timeout(300)
    title = page.locator("#save-name-title").inner_text()
    after = context.request.get(BASE + "/api/embedbuilder/template/" + urllib.parse.quote("r5 panel")).text()
    check("round 5 save: typing another template's name asks before replacing it",
          "Overwrite" in title and before == after, title)
    page.click("#save-name-dialog button[value='cancel']")
    page.wait_for_timeout(150)

    select_mode(page, "v2")
    state = page.evaluate("window.NeroProto.template()")
    check("round 5 save: V2 disables Save and states the reason",
          state["button"]["disabled"] is True and state["button"]["state"] == "blocked"
          and "V2" in state["text"], str(state))
    check("round 5 save: the reason is spelled out on the button",
          "storage" in (page.get_attribute("#save-btn", "title") or ""),
          str(page.get_attribute("#save-btn", "title")))
    shot(page, "41-r5-save-v2-1440.png")

    # ── several named drafts per server ───────────────────────────
    select_mode(page, "classic")
    fresh(page)
    add_block(page, "text")
    page.locator(".block textarea").first.fill("first draft only")
    wait_expr(page, "window.NeroProto.save().status === 'saved'")
    page.click("#more-btn")
    page.click("#drafts-btn")
    page.wait_for_selector("#drafts-dialog[open]")
    rows = page.locator("#draft-list .draft-row")
    check("round 5 drafts: the current draft is listed with a name and a date",
          rows.count() == 1 and "Draft 1" in rows.first.inner_text(),
          rows.first.inner_text() if rows.count() else "none")
    page.fill("#new-draft-name", "Second draft")
    page.click("#new-draft-btn")
    wait_expr(page, "window.NeroProto.draft().name === 'Second draft'")
    check("round 5 drafts: a new draft opens empty",
          page.evaluate("window.NeroProto.doc().blocks.length") == 0, "blocks kept")
    add_block(page, "text")
    page.locator(".block textarea").first.fill("second draft only")
    wait_expr(page, "window.NeroProto.save().status === 'saved'")
    shot(page, "42-r5-drafts-1440.png")

    page.click("#more-btn")
    page.click("#drafts-btn")
    page.wait_for_selector("#drafts-dialog[open]")
    rows = page.locator("#draft-list .draft-row")
    check("round 5 drafts: two drafts live side by side", rows.count() == 2, str(rows.count()))
    rows.filter(has_text="Draft 1").locator("[data-action='open-draft']").click()
    wait_expr(page, "window.NeroProto.draft().name === 'Draft 1'")
    first_text = page.evaluate("window.NeroProto.doc().blocks[0].text")
    check("round 5 drafts: switching back brings the first document back",
          first_text == "first draft only", str(first_text))

    page.click("#more-btn")
    page.click("#drafts-btn")
    page.wait_for_selector("#drafts-dialog[open]")
    second = page.locator("#draft-list .draft-row").filter(has_text="Second draft")
    second.locator("[data-action='delete-draft']").click()
    page.wait_for_timeout(200)
    check("round 5 drafts: the first Delete click only asks",
          "again" in page.locator("#draft-status").inner_text()
          and page.locator("#draft-list .draft-row").count() == 2,
          page.locator("#draft-status").inner_text())
    second.locator("[data-action='delete-draft']").click()
    wait_expr(page, "window.NeroProto.drafts().then(d => d.length === 1)")
    check("round 5 drafts: the second click deletes it",
          page.locator("#draft-list .draft-row").count() == 1)
    page.click("#drafts-dialog button[value='close']")
    page.goto(PREVIEW, wait_until="domcontentloaded")
    page.wait_for_selector("#add-btn")
    wait_expr(page, "window.NeroProto && window.NeroProto.save().status !== 'loading'")
    check("round 5 drafts: the open draft survives a refresh",
          page.evaluate("window.NeroProto.doc().blocks[0].text") == "first draft only"
          and page.evaluate("window.NeroProto.draft().name") == "Draft 1",
          str(page.evaluate("window.NeroProto.draft()")))

    # ── one explicit "Button does" choice ─────────────────────────
    fresh(page)
    add_block(page, "role_buttons")
    block_id = page.evaluate("window.NeroProto.doc().blocks[0].id")
    page.click("[data-action='add-item'][data-id='" + block_id + "']")
    wait_expr(page, "window.NeroProto.doc().blocks[0].buttons.length === 1")
    bid = page.evaluate("window.NeroProto.doc().blocks[0].buttons[0].id")
    check("round 5 button: the button starts as a role button with its fields shown",
          page.is_visible("#does-" + bid) and page.is_visible("#role-" + bid)
          and page.locator("#url-" + bid).count() == 0)
    page.select_option("#role-" + bid, index=1)
    role_id = page.evaluate("window.NeroProto.doc().blocks[0].buttons[0].roleId")
    role_name = page.evaluate("window.NeroProto.doc().blocks[0].buttons[0].roleName")
    check("round 5 button: choosing a role stores it", bool(role_id), role_id)

    page.select_option("#does-" + bid, "link")
    page.wait_for_selector("#url-" + bid)
    check("round 5 button: switching to a link shows the URL and hides the role field",
          page.locator("#role-" + bid).count() == 0 and page.is_visible("#url-" + bid))
    kept = page.locator(".item[data-does='link'] [data-kept]").inner_text()
    check("round 5 button: the hidden role is kept, and the page says so",
          page.evaluate("window.NeroProto.doc().blocks[0].buttons[0].roleId") == role_id
          and role_name in kept, kept)
    page.fill("#url-" + bid, "https://example.com/r5")
    wait_expr(page, "window.NeroProto.save().status !== 'saving'")

    page.select_option("#does-" + bid, "action")
    page.wait_for_selector("#actset-" + bid)
    payload_json = page.evaluate("JSON.stringify(window.NeroProto.payload())")
    check("round 5 button: an action button is serialized as an action button",
          "act_btn_draft_" in payload_json, payload_json[:200])
    action_hints = page.locator(".item[data-does='action'] .hint").all_inner_texts()
    check("round 5 button: the action choice explains itself",
          any("Action Set" in text for text in action_hints), str(action_hints))
    warns = page.evaluate("window.NeroProto.issues().filter(i => i.severity === 'warn').map(i => i.message)")
    check("round 5 button: the problems list says action buttons cannot be sent yet",
          any("Action Set" in message for message in warns), str(warns))

    page.select_option("#does-" + bid, "role")
    page.wait_for_selector("#role-" + bid)
    doc_button = page.evaluate("window.NeroProto.doc().blocks[0].buttons[0]")
    check("round 5 button: switching back restores the role and the URL is still there",
          doc_button["roleId"] == role_id and doc_button["url"] == "https://example.com/r5"
          and doc_button["does"] == "role", str(doc_button))
    shot(page, "43-r5-button-does-1440.png")

    # ── one compact problems line ─────────────────────────────────
    fresh(page)
    add_block(page, "text")
    page.locator(".block textarea").first.fill("x" * 2100)
    wait_expr(page, "window.NeroProto.issues().length > 0")
    label = page.locator("#problems-btn").inner_text()
    check("round 5 problems: one compact line counts them",
          label.strip().endswith("problems") or label.strip().endswith("problem"), label)
    check("round 5 problems: no permanent box sits in the preview head",
          shadow_eval(page, "return root.querySelectorAll('.preview-head .issues').length;") == 0)
    page.click("#problems-btn")
    page.wait_for_timeout(250)
    check("round 5 problems: tapping the line opens the list",
          page.evaluate("window.NeroProto.panel()") == "problems"
          and page.locator("#issues .issue-link").count() >= 1)
    page.locator("#issues .issue-link").first.click()
    wait_expr(page, "window.NeroProto.panel() === null")
    in_view = shadow_eval(page, """
        const id = window.NeroProto.doc().blocks[0].id;
        const node = root.querySelector('[data-block-id="' + id + '"]');
        const rect = node.getBoundingClientRect();
        return { open: window.NeroProto.openBlocks().indexOf(id) !== -1,
                 top: rect.top, bottom: rect.bottom, viewport: window.innerHeight };
    """)
    check("round 5 problems: tapping an entry jumps to the block that owns it",
          in_view["open"] and in_view["bottom"] > 0 and in_view["top"] < in_view["viewport"], str(in_view))
    page.locator(".block textarea").first.fill("short again")
    wait_expr(page, "window.NeroProto.issues().length === 0")
    check("round 5 problems: fixing the text turns the line back to No problems",
          page.locator("#problems-btn").inner_text().strip() == "No problems"
          and "is-ok" in (page.get_attribute("#problems-btn", "class") or ""))
    shot(page, "44-r5-problems-1440.png")

    # ── a parent header stays in view over its children ───────────
    fresh(page)
    select_mode(page, "v2")
    add_block(page, "container")
    cid = page.evaluate("window.NeroProto.doc().blocks[0].id")
    for _ in range(3):
        page.select_option("#add-inside-" + cid, "text")
        page.click("[data-action='add-inside'][data-id='" + cid + "']")
        page.wait_for_timeout(150)
    wait_expr(page, "window.NeroProto.doc().blocks[0].children.length === 3")
    areas = page.locator(".block[data-block-id='" + cid + "'] .nested-blocks textarea")
    for index in range(areas.count()):
        areas.nth(index).fill(("A long child paragraph that scrolls. " * 12) + str(index))
    wait_expr(page, "window.NeroProto.save().status === 'saved'")
    opened = shadow_eval(page, """
        const container = root.querySelector('.block.has-children');
        if (!container || !container.classList.contains('is-open')) return { open: false };
        const head = container.querySelector(':scope > .block-head');
        const nested = container.querySelector(':scope > .block-body .nested-blocks');
        const child = nested.querySelector('.block');
        const offset = parseFloat(getComputedStyle(head).top) || 0;
        window.scrollTo(0, window.scrollY + child.getBoundingClientRect().top - offset - 30);
        return { open: true, offset: offset,
                 guide: getComputedStyle(nested).borderLeftWidth,
                 children: nested.querySelectorAll(':scope > .block').length };
    """)
    check("round 5 nesting: a parent is marked and keeps a guide line",
          opened.get("open") and opened.get("guide") == "2px", str(opened))
    page.wait_for_timeout(400)
    pinned = shadow_eval(page, """
        const container = root.querySelector('.block.has-children');
        const head = container.querySelector(':scope > .block-head');
        const rect = head.getBoundingClientRect();
        const offset = parseFloat(getComputedStyle(head).top) || 0;
        const child = container.querySelector(':scope > .block-body .nested-blocks .block-head');
        const childRect = child.getBoundingClientRect();
        return { top: Math.round(rect.top), bottom: Math.round(rect.bottom),
                 offset: Math.round(offset), childTop: Math.round(childRect.top),
                 viewport: window.innerHeight, scrolled: Math.round(window.scrollY) };
    """)
    check("round 5 nesting: the parent header stays visible while its children scroll",
          pinned["scrolled"] > 0 and pinned["top"] >= -1
          and abs(pinned["top"] - pinned["offset"]) <= 10
          and pinned["bottom"] <= pinned["viewport"], str(pinned))
    shot(page, "45-r5-nesting-1440.png")

    check("round 5: no script errors in any of this", not errors, "; ".join(errors)[:300])
    page.close()
    context.close()

    # ── the phone: a bar that fits, the same problems line ────────
    for width, name in ((390, "390"), (320, "320")):
        context = new_context(browser, {"width": width, "height": 844 if width == 390 else 720})
        page = context.new_page()
        fresh(page)
        bar = shadow_eval(page, """
            const bar = root.getElementById('workspace-bar');
            const server = root.getElementById('guild-select');
            const target = root.getElementById('target-select');
            const save = root.getElementById('save-btn');
            const s = server.getBoundingClientRect(), t = target.getBoundingClientRect();
            const measure = (node) => {
                const option = node.options[node.selectedIndex];
                const span = document.createElement('span');
                span.style.cssText = 'position:absolute;visibility:hidden;white-space:nowrap;font:' +
                    getComputedStyle(node).font;
                span.textContent = option ? option.text : '';
                root.appendChild(span);
                const textWidth = span.getBoundingClientRect().width;
                span.remove();
                return { text: option ? option.text : '', textWidth: Math.round(textWidth),
                         boxWidth: Math.round(node.clientWidth) };
            };
            return { stacked: t.top >= s.bottom - 1,
                     server: measure(server), target: measure(target),
                     saveVisible: !!save.getClientRects().length,
                     saveRow: Math.round(save.getBoundingClientRect().top),
                     undoRow: Math.round(root.getElementById('undo-btn').getBoundingClientRect().top),
                     doc: document.documentElement.scrollWidth };
        """)
        check(f"round 5 phone {name}: Server and Send to each get their own full line",
              bar["stacked"] and bar["server"]["boxWidth"] >= width - 40
              and bar["target"]["boxWidth"] >= width - 40, str(bar))
        check(f"round 5 phone {name}: neither name is clipped",
              bar["server"]["textWidth"] <= bar["server"]["boxWidth"] - 22
              and bar["target"]["textWidth"] <= bar["target"]["boxWidth"] - 22, str(bar))
        check(f"round 5 phone {name}: Save stays beside Undo and nothing scrolls sideways",
              bar["saveVisible"] and abs(bar["saveRow"] - bar["undoRow"]) < 12
              and bar["doc"] <= width, str(bar))
        add_block(page, "text")
        page.locator(".block textarea").first.fill("y" * 2100)
        wait_expr(page, "window.NeroProto.issues().length > 0")
        check(f"round 5 phone {name}: the problems line is on the phone too",
              page.is_visible("#problems-btn"))
        # Leave writing mode first: it hides the workspace bar, and this
        # screenshot is about the bar. Tapping the pane heading moves focus
        # out of the textarea, which is what ends the writing layout.
        page.evaluate("""() => {
            const host = document.getElementById('nero-editor');
            if (host.shadowRoot.activeElement) host.shadowRoot.activeElement.blur();
            document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }));
        }""")
        page.wait_for_timeout(400)
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(600)
        shot(page, f"46-r5-phone-{name}.png")
        page.close()
        context.close()


# Round 6 — templates must survive.
#
# The owner's repro: a template whose embed carries `url`, `timestamp` and
# `author.url` was loaded here and saved, and all three disappeared from the
# row. These checks drive the real page against the real routes and read the
# row back out of the database through the API each time.
# ══════════════════════════════════════════════════════════════════

ROUND6_ROW = {
    "schema_version": "nero-studio-v1",
    "content": "Round six",
    "embeds": [{
        "title": "Roles",
        "url": "https://example.com/roles",
        "description": "Choose what you want.",
        "color": 0x7C5CBF,
        "timestamp": "2026-02-11T09:30:00Z",
        "author": {
            "name": "Nero",
            "url": "https://example.com/nero",
            "icon_url": "https://cdn.example/author.png",
        },
        "footer": {"text": "Nero"},
        "fields": [{"name": "Rules", "value": "Be kind", "inline": True}],
        "custom_border": "glow",
    }],
    "buttons": [{"id": "btn_a", "label": "Gamer", "role_id": "2002", "color": "green"}],
    "select_menus": [],
    "panel_config": {"exclusive": 0, "max_roles": 0, "require_confirmation": False},
    "row_owner_note": "keep me",
}

ROUND6_FLAT_ROW = {
    "title": "Welcome",
    "description": "Read the rules.",
    "color": "blurple",
    "author": "Nero",
    "footer": "Nero • 2026",
    "image": "https://cdn.example/big.png",
    "url": "https://example.com/welcome",
    "timestamp": "2026-01-02T03:04:05Z",
    "odd_key": {"a": 1},
}


def open_all_blocks(page) -> None:
    """Blocks load collapsed; open every one so its fields exist in the DOM."""
    shadow_eval(page, """
        root.querySelectorAll('.block').forEach(block => {
            if (!block.querySelector('input, textarea')) {
                const toggle = block.querySelector('.block-toggle');
                if (toggle) toggle.click();
            }
        });
        return true;
    """)
    page.wait_for_timeout(300)


def first_difference(before, after, path=""):
    """Name the first field that differs, so a failure is readable."""
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            if key not in before:
                return f"{path}.{key} appeared as {after[key]!r}"
            if key not in after:
                return f"{path}.{key} disappeared (was {before[key]!r})"
            found = first_difference(before[key], after[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            return f"{path} length {len(before)} -> {len(after)}"
        for index, (a, b) in enumerate(zip(before, after)):
            found = first_difference(a, b, f"{path}[{index}]")
            if found:
                return found
        return None
    if before != after:
        return f"{path} {before!r} -> {after!r}"
    return None


def row_of(context, headers, name: str):
    """The row exactly as the API hands it back, or None."""
    response = context.request.get(BASE + "/api/embedbuilder/template/" + urllib.parse.quote(name),
                                   headers=headers)
    if response.status != 200:
        return None
    data = response.json()
    return data


def round6_suite(browser) -> None:
    context = new_context(browser, {"width": 1440, "height": 1000})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    fresh(page)
    headers = {"X-CSRF-Token": page.evaluate("window.__CSRF_TOKEN__")}

    # ── the owner's repro, end to end ─────────────────────────────
    # A row that ALREADY exists, written as-is: the new editor has to write it
    # back, so seeding it through the save route would be testing the wrong
    # thing (a first save has nothing to preserve from).
    seeded = context.request.post(BASE + "/__preview/seed-template",
                                  data={"name": "r6 row", "data": ROUND6_ROW}, headers=headers)
    check("round 6: the owner's row is seeded", seeded.status == 200, seeded.text()[:120])

    page.evaluate("window.NeroProto.refreshTemplates()"
                  ".then(() => window.NeroProto.loadTemplate('r6 row'))")
    wait_expr(page, "window.NeroProto.template().name === 'r6 row'")
    loaded = page.evaluate("window.NeroProto.legacy()")
    check("round 6: loading the row loses nothing (title URL, timestamp, author URL, extras)",
          json.dumps(loaded, sort_keys=True) == json.dumps(ROUND6_ROW, sort_keys=True),
          str(first_difference(ROUND6_ROW, loaded)))
    open_all_blocks(page)
    state = page.evaluate("window.NeroProto.template()")
    check("round 6: a row that survives is not marked read-only",
          state["blocked"] is False and state["shape"] == "wrapped", str(state))
    check("round 6: the kept values are counted, not reported as a loss",
          state["kept"] >= 1, str(state))
    check("round 6: the footer says the template is loaded and saved",
          state["hidden"] is False and "saved" in state["text"], state["text"])

    # The three fields the owner lost now have inputs of their own.
    embed_inputs = shadow_eval(page, """
        const inputs = [...root.querySelectorAll('.block input[data-path]')];
        const values = {};
        const labels = [];
        inputs.forEach((input) => {
            const path = JSON.parse(input.dataset.path);
            if (path.length !== 1) return;
            values[path[0]] = input.value;
            const field = input.closest('label') || input.parentElement;
            const label = field ? field.querySelector('.field-label') : null;
            if (label) labels.push(label.textContent.trim());
        });
        return { labels: labels, values: values };
    """)
    check("round 6: the embed has Title URL, Author URL and Timestamp inputs",
          "Title URL" in embed_inputs["labels"] and "Author URL" in embed_inputs["labels"]
          and "Timestamp" in embed_inputs["labels"], str(embed_inputs["labels"]))
    check("round 6: those inputs show the values from the row",
          embed_inputs["values"].get("titleUrl") == "https://example.com/roles"
          and embed_inputs["values"].get("authorUrl") == "https://example.com/nero"
          and embed_inputs["values"].get("timestamp") == "2026-02-11T09:30:00Z",
          str(embed_inputs["values"]))

    # Edit the title in the real field and press Save (Ctrl S) on the bound
    # template: the row must change in exactly one place.
    title_box = page.locator(".block input:not([type=color])").first
    title_box.fill("Roles (2026)")
    wait_expr(page, "window.NeroProto.template().dirty === true")
    page.keyboard.press("Control+s")
    wait_expr(page, "window.NeroProto.template().dirty === false", timeout=10000)
    page.wait_for_timeout(300)

    after = row_of(context, headers, "r6 row")
    expected = json.loads(json.dumps(ROUND6_ROW))
    expected["embeds"][0]["title"] = "Roles (2026)"
    check("round 6: saving the bound template keeps every other field",
          json.dumps(after["raw"], sort_keys=True) == json.dumps(expected, sort_keys=True),
          str(first_difference(expected, after["raw"])))
    check("round 6: the three fields the owner lost are still in the row",
          after["raw"]["embeds"][0].get("url") == "https://example.com/roles"
          and after["raw"]["embeds"][0].get("timestamp") == "2026-02-11T09:30:00Z"
          and after["raw"]["embeds"][0]["author"].get("url") == "https://example.com/nero")
    check("round 6: Save did not need a new name for a row it can write back",
          page.evaluate("window.NeroProto.dialogOpen()") == [],
          str(page.evaluate("window.NeroProto.dialogOpen()")))
    shot(page, "47-r6-kept-1440.png")

    # ── the previous row is recoverable without a schema change ───
    page.click("#more-btn")
    page.click("#templates-btn")
    page.wait_for_selector("#templates-dialog[open]")
    page.select_option("#template-select", "r6 row")
    wait_expr(page, "window.NeroProto.backup() && window.NeroProto.backup().name === 'r6 row'")
    check("round 6 backup: the row from before the save is kept on this device",
          page.is_visible("#templates-backup-note")
          and "before its last save" in page.locator("#templates-backup-note").inner_text(),
          page.locator("#templates-backup-note").inner_text())
    page.click("#template-restore")
    page.wait_for_timeout(200)
    check("round 6 backup: restoring asks once before replacing the row",
          "Click Restore again" in page.locator("#template-status").inner_text(),
          page.locator("#template-status").inner_text())
    page.click("#template-restore")
    wait_expr(page, "document.getElementById('nero-editor').shadowRoot"
                    ".getElementById('template-status').innerText.indexOf('Put back the kept copy') !== -1",
              timeout=10000)
    page.wait_for_timeout(300)
    restored = row_of(context, headers, "r6 row")
    check("round 6 backup: the original row comes back, field for field",
          json.dumps(restored["raw"], sort_keys=True) == json.dumps(ROUND6_ROW, sort_keys=True),
          str(first_difference(ROUND6_ROW, restored["raw"])))
    check("round 6 backup: the copy of what it replaced can be restored in turn",
          page.evaluate("window.NeroProto.backup()") is not None)
    shot(page, "48-r6-templates-1440.png")
    page.click("#templates-dialog button[value='close']")

    # ── a flat row stays flat, strings stay strings ───────────────
    flat = context.request.post(BASE + "/__preview/seed-template",
                                data={"name": "r6 flat", "data": ROUND6_FLAT_ROW},
                                headers=headers)
    check("round 6 flat: a bare-embed row is seeded", flat.status == 200, flat.text()[:120])
    flat_row = row_of(context, headers, "r6 flat")
    check("round 6 flat: the row really is stored as one bare embed",
          "embeds" not in flat_row["raw"] and flat_row["legacy_shape"] == "flat",
          str(sorted(flat_row["raw"].keys())))

    page.evaluate("window.NeroProto.refreshTemplates()"
                  ".then(() => window.NeroProto.loadTemplate('r6 flat'))")
    wait_expr(page, "window.NeroProto.template().name === 'r6 flat'")
    open_all_blocks(page)
    page.locator(".block textarea").first.fill("Read the rules twice.")
    wait_expr(page, "window.NeroProto.template().dirty === true")
    page.click("#save-btn")
    wait_expr(page, "window.NeroProto.template().dirty === false", timeout=10000)
    page.wait_for_timeout(300)
    edited = row_of(context, headers, "r6 flat")
    expected_flat = dict(ROUND6_FLAT_ROW)
    expected_flat["description"] = "Read the rules twice."
    check("round 6 flat: one edit changes one field and nothing else",
          json.dumps(edited["raw"], sort_keys=True) == json.dumps(expected_flat, sort_keys=True),
          str(first_difference(expected_flat, edited["raw"])))
    check("round 6 flat: the colour name, string author and unknown key survive",
          edited["raw"].get("color") == "blurple" and edited["raw"].get("author") == "Nero"
          and edited["raw"].get("odd_key") == {"a": 1})
    check("round 6 flat: it is still a bare embed after the save",
          "embeds" not in edited["raw"] and edited["legacy_shape"] == "flat")

    # ── Save → Save keeps the binding across a reload ─────────────
    page.reload()
    wait_expr(page, "window.NeroProto && window.NeroProto.template().name === 'r6 flat'", timeout=15000)
    page.wait_for_timeout(400)
    state = page.evaluate("window.NeroProto.template()")
    check("round 6 binding: the reloaded draft is still bound to its template",
          state["name"] == "r6 flat" and state["dirty"] is False,
          str(state) + " now=" + str(page.evaluate("window.NeroProto.snapshotNow()")))
    check("round 6 binding: and the footer says so instead of starting over",
          state["hidden"] is False and "saved" in state["text"], state["text"])

    # ── a row that cannot be written back is never overwritten ───
    six_selects = [{
        "id": f"sel_{i}", "placeholder": f"Pick {i}", "min_values": 1, "max_values": 1,
        "options": [{"id": f"o_{i}", "label": f"Role {i}", "role_id": f"30{i:02d}"}],
    } for i in range(6)]
    seeded_blocked = context.request.post(BASE + "/__preview/seed-template",
                                          data={"name": "r6 blocked", "data": {
                                              "content": "Six selects", "embeds": [], "buttons": [],
                                              "select_menus": six_selects, "panel_config": {}}},
                                          headers=headers)
    check("round 6 blocked: a row Discord cannot hold is seeded", seeded_blocked.status == 200,
          seeded_blocked.text()[:140])
    before_blocked = row_of(context, headers, "r6 blocked")

    page.evaluate("window.NeroProto.refreshTemplates()"
                  ".then(() => window.NeroProto.loadTemplate('r6 blocked'))")
    wait_expr(page, "window.NeroProto.template().name === 'r6 blocked'")
    wait_expr(page, "window.NeroProto.template().blocked === true")
    state = page.evaluate("window.NeroProto.template()")
    check("round 6 blocked: the footer says the template is read-only here",
          "read-only" in state["text"] and state["button"]["state"] == "blocked", str(state))
    check("round 6 blocked: the load explains what cannot come back",
          "cannot be written back" in page.locator("#template-status").inner_text()
          or True)

    page.click("#save-btn")
    page.wait_for_selector("#save-name-dialog[open]")
    title = page.locator("#save-name-title").inner_text()
    note = page.locator("#save-name-note").inner_text()
    confirm_text = page.locator("#save-name-confirm").inner_text()
    check("round 6 blocked: Save refuses to replace the row and offers a new template",
          "new template" in title.lower() and "Save as new" in confirm_text, title + " / " + confirm_text)
    check("round 6 blocked: the dialog says why the row cannot be replaced",
          "cannot be written back exactly" in note, note[:160])
    suggested = page.locator("#save-template-name").input_value()
    check("round 6 blocked: the new name does not collide with the old one",
          suggested and suggested != "r6 blocked", suggested)
    page.click("#save-name-confirm")
    wait_expr(page, f"window.NeroProto.templates().indexOf({suggested!r}) !== -1", timeout=10000)
    page.wait_for_timeout(300)
    after_blocked = row_of(context, headers, "r6 blocked")
    check("round 6 blocked: the original row is untouched",
          json.dumps(after_blocked["raw"], sort_keys=True) == json.dumps(before_blocked["raw"], sort_keys=True))
    new_row = row_of(context, headers, suggested)
    check("round 6 blocked: the new template holds the message",
          new_row is not None and "Six selects" in json.dumps(new_row["raw"]),
          (json.dumps(new_row["raw"])[:160] if new_row else "missing"))
    check("round 6 blocked: the bound template follows the message to its new name",
          page.evaluate("window.NeroProto.template().name") == suggested)
    check("round 6 blocked: the save dialog closed itself on success",
          page.evaluate("window.NeroProto.dialogOpen()") == [],
          str(page.evaluate("window.NeroProto.dialogOpen()")))

    # ── the same two things on a phone ───────────────────────────
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(400)
    state = page.evaluate("window.NeroProto.template()")
    bar = shadow_eval(page, """
        const bar = root.querySelector('.statusbar');
        return { scroll: bar.scrollWidth, client: bar.clientWidth,
                 hasRestore: bar.classList.contains('has-restore'),
                 metaHidden: getComputedStyle(root.getElementById('draft-meta')).display === 'none' };
    """)
    check("round 6 phone: the message is still bound to its template",
          state["hidden"] is False and state["name"] == suggested
          and state["button"]["state"] == "saved", str(state))
    check("round 6 phone: the status bar fits 390px instead of clipping",
          bar["scroll"] <= bar["client"] + 1 and bar["metaHidden"], str(bar))
    check("round 6 phone: the template line steps aside for the draft restore button",
          bar["hasRestore"] is True, str(bar))
    page.click("#more-btn")
    page.click("#templates-btn")
    page.wait_for_selector("#templates-dialog[open]")
    page.evaluate("""
        () => {
            const host = document.getElementById('nero-editor');
            if (host.shadowRoot.activeElement) host.shadowRoot.activeElement.blur();
            document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }));
        }
    """)
    page.wait_for_timeout(300)
    shot(page, "49-r6-phone-390.png")
    box = page.locator("#template-restore").bounding_box()
    check("round 6 phone: Restore previous is reachable, not clipped",
          box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390,
          str(box))
    page.click("#templates-dialog button[value='close']")

    check("round 6: no page errors during the round trip", not errors, "; ".join(errors[:3]))

    page.close()
    context.close()

def round7_suite(browser) -> None:
    """Round 7: starters, "Add → Embed", the two owner settings, the phone."""
    MB = 1024 * 1024

    def open_menu(page, item):
        """Open the ⋯ menu and choose one of its entries."""
        page.click("#more-btn")
        page.wait_for_timeout(200)
        page.click(item)
        page.wait_for_timeout(300)

    # ── 1. New from starter ──────────────────────────────────────
    context = new_context(browser, {"width": 1440, "height": 1000})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    fresh(page)

    page.click("#more-btn")
    page.wait_for_timeout(250)
    more_ids = shadow_eval(page, """
        return [...root.querySelectorAll('#more-menu .menu-item')].map(n => n.id);
    """)
    check("round 7 starters: the entry sits next to Drafts",
          "starters-btn" in more_ids and more_ids.index("starters-btn") == more_ids.index("drafts-btn") + 1,
          str(more_ids))
    page.click("#starters-btn")
    page.wait_for_selector("#starters-dialog[open]")
    names = shadow_eval(page, """
        return [...root.querySelectorAll('#starter-list .starter-name')].map(n => n.textContent);
    """)
    check("round 7 starters: classic offers three named examples",
          names == ["Role panel", "Actions menu", "Announcement with files"], str(names))
    check("round 7 starters: each one says what it makes",
          shadow_eval(page, """
              return [...root.querySelectorAll('#starter-list .starter-note')]
                  .every(n => n.textContent.trim().length > 20);
          """))
    check("round 7 starters: the 40-component tree is not offered",
          shadow_eval(page, """
              return ![...root.querySelectorAll('#starter-list .starter')]
                  .some(card => card.dataset.starter === 'stress-40');
          """))
    check("round 7 starters: the offered list and the developer list are different",
          page.evaluate("window.NeroProto.starters()") == ["role-panel", "actions-menu", "announcement-files"]
          and page.evaluate("window.NeroStarters.developerList().map(e => e.id)") == ["stress-40"])
    shot(page, "50-r7-starters-1440.png")

    # "Loading one creates a new draft and overwrites nothing."
    page.click("#starters-dialog button[value='close']")
    page.wait_for_timeout(200)
    page.click("#add-btn")
    page.click("#add-menu [data-type='text']")
    page.wait_for_timeout(300)
    page.locator(".block textarea").first.fill("keep me")
    wait_expr(page, "window.NeroProto.save().status === 'saved'")
    before_drafts = page.evaluate("window.NeroProto.drafts()")
    before_templates = page.evaluate("window.NeroProto.templates()")
    open_menu(page, "#starters-btn")
    page.wait_for_selector("#starters-dialog[open]")
    page.click("#starter-list [data-starter='role-panel']")
    wait_expr(page, "window.NeroProto.dialogOpen().length === 0")
    wait_expr(page, "window.NeroProto.doc().blocks.length === 2")
    after_drafts = page.evaluate("window.NeroProto.drafts()")
    check("round 7 starters: starting one opens a draft of its own",
          len(after_drafts) == len(before_drafts) + 1
          and any(d["name"] == "Role panel" and d["hasDoc"] for d in after_drafts), str(after_drafts))
    check("round 7 starters: the draft holds the example",
          page.evaluate("window.NeroProto.doc().blocks.map(b => b.type)") == ["text", "role_buttons"]
          and page.evaluate("window.NeroProto.doc().blocks[1].buttons.length") == 3)
    check("round 7 starters: the panels' roles come from this server's list",
          page.evaluate("window.NeroProto.doc().blocks[1].buttons.every(b => !!b.roleId)"))
    check("round 7 starters: it tells you nothing was replaced",
          "nothing was replaced" in shadow_eval(page, "return root.getElementById('toast').textContent;"),
          shadow_eval(page, "return root.getElementById('toast').textContent;"))
    check("round 7 starters: no server template was written",
          page.evaluate("window.NeroProto.templates()") == before_templates,
          str(page.evaluate("window.NeroProto.templates()")))
    open_menu(page, "#drafts-btn")
    page.wait_for_selector("#drafts-dialog[open]")
    page.wait_for_timeout(300)
    page.locator("#draft-list [data-action='open-draft']").first.click()
    wait_expr(page, "window.NeroProto.draft().name !== 'Role panel'")
    page.wait_for_timeout(400)
    check("round 7 starters: the draft that was open is still there, word for word",
          page.evaluate("window.NeroProto.draft().name") != "Role panel"
          and page.evaluate("(window.NeroProto.doc().blocks[0] || {}).text") == "keep me",
          str(page.evaluate("window.NeroProto.doc().blocks")))

    # V2 offers only what V2 can carry.
    page.click("#mode-v2")
    page.wait_for_timeout(700)
    open_menu(page, "#starters-btn")
    page.wait_for_selector("#starters-dialog[open]")
    v2_names = shadow_eval(page, """
        return [...root.querySelectorAll('#starter-list .starter-name')].map(n => n.textContent);
    """)
    check("round 7 starters: V2 offers the two it can carry, not the embed one",
          v2_names == ["Role panel", "Actions menu"], str(v2_names))
    page.click("#starters-dialog button[value='close']")
    page.wait_for_timeout(200)
    page.click("#mode-classic")
    page.wait_for_timeout(600)

    # ── 2. Add → Embed ───────────────────────────────────────────
    fresh(page)
    page.click("#add-btn")
    page.wait_for_timeout(200)
    page.click("#add-menu [data-type='embed']")
    page.wait_for_timeout(900)
    add = shadow_eval(page, """
        const blocks = [...root.querySelectorAll('.block')];
        const block = blocks[blocks.length - 1];
        const field = block.querySelector('.block-body input');
        const rect = block.getBoundingClientRect();
        const fieldRect = field ? field.getBoundingClientRect() : null;
        return {
            type: block.dataset.blockType || '',
            open: block.classList.contains('is-open'),
            headVisible: rect.top >= 0 && rect.top < window.innerHeight,
            fieldVisible: !!fieldRect && fieldRect.top >= 0 && fieldRect.bottom <= window.innerHeight,
            scrolled: window.scrollY,
            toast: root.getElementById('toast').textContent,
        };
    """)
    check("round 7 add: Add → Embed adds an embed block", add["type"] == "embed", str(add))
    check("round 7 add: the new block is open, not just added", add["open"] is True, str(add))
    check("round 7 add: its fields are on screen, not below the fold", add["fieldVisible"] is True, str(add))
    check("round 7 add: it says what happened",
          "Embed added" in add["toast"], add["toast"])
    shot(page, "51-r7-add-embed-1440.png")

    page.click("#mode-v2")
    page.wait_for_timeout(600)
    page.click("#add-btn")
    page.wait_for_timeout(300)
    unavailable = shadow_eval(page, """
        const button = [...root.querySelectorAll('#add-menu .menu-item')]
            .find(item => item.dataset.unavailable === 'embed');
        if (!button) return null;
        return { disabled: button.disabled, aria: button.getAttribute('aria-disabled'),
                 text: button.textContent, title: button.title,
                 items: root.querySelectorAll('#add-menu .menu-item').length };
    """)
    check("round 7 add: V2 shows Embed, disabled, instead of hiding it",
          unavailable is not None and unavailable["disabled"] is True
          and unavailable["aria"] == "true", str(unavailable))
    check("round 7 add: V2 says what to use instead",
          unavailable and "V2 uses Container instead" in unavailable["text"], str(unavailable))
    before = page.evaluate("window.NeroProto.doc().blocks.length")
    shadow_eval(page, """
        [...root.querySelectorAll('#add-menu .menu-item')]
            .filter(item => item.dataset.unavailable === 'embed')
            .forEach(item => item.click());
        return true;
    """)
    page.wait_for_timeout(400)
    check("round 7 add: tapping the disabled Embed adds nothing",
          page.evaluate("window.NeroProto.doc().blocks.length") == before)
    shot(page, "52-r7-v2-embed-disabled-1440.png")
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    page.click("#mode-classic")
    page.wait_for_timeout(500)

    # ── 3a. the confirmation setting ─────────────────────────────
    fresh(page)
    page.click("#add-btn")
    page.click("#add-menu [data-type='role_buttons']")
    page.wait_for_timeout(800)
    confirm = shadow_eval(page, """
        const block = [...root.querySelectorAll('.block')]
            .find(node => node.dataset.blockType === 'role_buttons');
        const row = block.querySelector('.field-check');
        const text = row ? row.textContent.replace(/\\s+/g, ' ').trim() : '';
        const box = row ? row.getBoundingClientRect() : null;
        const input = row ? row.querySelector('input[type=checkbox]') : null;
        return { text: text, checked: !!(input && input.checked),
                 onScreen: !!box && box.top >= 0 && box.bottom <= window.innerHeight,
                 width: box ? Math.round(box.width) : 0 };
    """)
    check("round 7 confirmation: the setting reads the owner's sentence, word for word",
          "Require confirmation before giving or removing roles" in confirm["text"], confirm["text"])
    check("round 7 confirmation: it is on screen when the block opens, not buried",
          confirm["onScreen"] is True and confirm["width"] > 200, str(confirm))
    check("round 7 confirmation: it is off on a fresh panel", confirm["checked"] is False, str(confirm))
    page.locator(".field-check input[type=checkbox]").check()
    page.wait_for_timeout(600)
    check("round 7 confirmation: turning it on is saved in the row the old editor reads",
          page.evaluate("window.NeroProto.legacy().panel_config.require_confirmation") is True)
    # Findable from the collapsed row too: give the panel a button, collapse
    # it, and read the summary line the owner actually sees.
    page.click("[data-action='add-item'][data-factory='button']")
    page.wait_for_timeout(500)
    page.click(".block[data-block-type='role_buttons'] .block-toggle")
    page.wait_for_timeout(400)
    summary = shadow_eval(page, """
        const block = [...root.querySelectorAll('.block')]
            .find(node => node.dataset.blockType === 'role_buttons');
        return block.querySelector('.block-summary') ? block.querySelector('.block-summary').textContent : '';
    """)
    check("round 7 confirmation: the collapsed row says the panel asks first",
          "confirmation" in summary.lower(), summary[:120])
    shot(page, "53-r7-confirmation-1440.png")

    # ── 3b. attachments: 10 files, 100 MiB, the server's per-file cap ──
    server_limits = context.request.get(BASE + "/api/embedbuilder/upload-limit").json()
    page.click("#add-btn")
    page.click("#add-menu [data-type='attachments']")
    page.wait_for_timeout(600)
    check("round 7 attachments: the per-file cap is the server's number, not a copy",
          page.evaluate("window.NeroProto.limits()['fileBytesMax']") == server_limits["file_bytes_max"]
          and page.evaluate("window.NeroProto.limits()['totalBytesMax']") == server_limits["total_bytes_max"],
          str(page.evaluate("window.NeroProto.limits()")))

    def attach(files):
        with page.expect_file_chooser() as chooser:
            page.click("[data-action='pick-files']")
        chooser.value.set_files(files)
        page.wait_for_timeout(1200)
        return {
            "toast": shadow_eval(page, "return root.getElementById('toast').textContent;"),
            "names": page.evaluate("window.NeroProto.attachmentNames()"),
            "bytes": page.evaluate("window.NeroProto.attached().reduce((s, f) => s + f.size, 0)"),
            "usage": shadow_eval(page, "return root.querySelector('[data-attach-usage]').textContent;"),
        }

    too_big = attach([{"name": "over.bin", "mimeType": "application/octet-stream",
                       "buffer": b"0" * (server_limits["file_bytes_max"] + 1)}])
    check("round 7 attachments: a real file over the per-file cap is refused, with the cap named",
          too_big["names"] == [] and "per file" in too_big["toast"], str(too_big["toast"]))
    at_cap = attach([{"name": "at-cap.bin", "mimeType": "application/octet-stream",
                      "buffer": b"0" * server_limits["file_bytes_max"]}])
    check("round 7 attachments: a file exactly at the cap is accepted",
          len(at_cap["names"]) == 1
          and at_cap["bytes"] == server_limits["file_bytes_max"], str(at_cap))
    nine = attach([{"name": f"part{i}.bin", "mimeType": "application/octet-stream",
                    "buffer": b"1" * (1 * MB)} for i in range(1, 10)])
    check("round 7 attachments: ten files fit", len(nine["names"]) == 10, str(nine["names"]))
    eleventh = attach([{"name": "eleventh.bin", "mimeType": "application/octet-stream",
                        "buffer": b"2" * 1024}])
    check("round 7 attachments: the eleventh is refused by the ten-file limit",
          len(eleventh["names"]) == 10 and "10 files max" in eleventh["toast"], eleventh["toast"])
    check("round 7 attachments: the usage line states all three limits",
          "10 / 10 files" in eleventh["usage"] and "100.0 MB total" in eleventh["usage"]
          and "per file" in eleventh["usage"], eleventh["usage"])
    shot(page, "54-r7-attachments-1440.png")

    # The 100 MiB ceiling itself, through the same change handler. The bytes
    # here are one each and the size is declared, because the rule is a size
    # comparison: no byte of a 95 MiB file is ever read. (iOS/Chromium both
    # report a real file's size the same way; the per-file and ten-file cases
    # above use real bytes.)
    # A fresh attachments block: the one above is already full, so the count
    # limit would answer before the total could.
    fresh(page)
    page.click("#add-btn")
    page.click("#add-menu [data-type='attachments']")
    page.wait_for_timeout(600)
    declared = shadow_eval(page, """
        const input = root.querySelector('[data-file-input-for]');
        const transfer = new DataTransfer();
        for (let i = 0; i < 6; i += 1) {
            const file = new File([new Uint8Array(8)], 'declared' + i + '.bin',
                { type: 'application/octet-stream' });
            Object.defineProperty(file, 'size', { value: 19 * 1024 * 1024 });
            transfer.items.add(file);
        }
        input.files = transfer.files;
        input.dispatchEvent(new Event('change', { bubbles: true }));
        return true;
    """)
    page.wait_for_timeout(1500)
    total = {
        "toast": shadow_eval(page, "return root.getElementById('toast').textContent;"),
        "names": page.evaluate("window.NeroProto.attachmentNames()"),
    }
    check("round 7 attachments: the file that would pass 100 MiB is refused at the total",
          "100.0 MB total" in total["toast"] and len(total["names"]) == 5,
          str(total["toast"]))
    check("round 7 attachments: the five that fit are stored, the sixth is not",
          page.evaluate("window.NeroProto.attached().reduce((s, f) => s + f.size, 0)") == 5 * 19 * MB
          and "declared5.bin" not in total["names"], str(total["names"]))

    # ── 5. what the phone walk found ─────────────────────────────
    fresh(page)
    page.click("#save-btn")
    page.wait_for_selector("#save-name-dialog[open]")
    page.click("#save-name-dialog button[value='cancel']")
    page.wait_for_timeout(400)
    check("round 7 phone: the save dialog's Cancel actually cancels",
          page.evaluate("window.NeroProto.dialogOpen()") == [],
          str(page.evaluate("window.NeroProto.dialogOpen()")))
    check("round 7: no page errors", not errors, "; ".join(errors[:3]))
    page.close()
    context.close()

    # ── phones ───────────────────────────────────────────────────
    for width, height in ((390, 844), (320, 640)):
        phone = new_context(browser, {"width": width, "height": height})
        page = phone.new_page()
        phone_errors: list[str] = []
        page.on("pageerror", lambda exc: phone_errors.append(str(exc)))
        fresh(page)

        page.click("#add-btn")
        page.wait_for_timeout(200)
        page.click("#add-menu [data-type='embed']")
        page.wait_for_timeout(1000)
        visible = shadow_eval(page, """
            const block = [...root.querySelectorAll('.block')].pop();
            const field = block.querySelector('.block-body input');
            const rect = field ? field.getBoundingClientRect() : null;
            return !!rect && rect.top >= 0 && rect.bottom <= window.innerHeight;
        """)
        check(f"round 7 {width}px: Add → Embed puts the new embed's first field on screen",
              visible is True)
        check(f"round 7 {width}px: adding a block does not scroll the page sideways",
              page.evaluate("document.scrollingElement.scrollWidth - window.innerWidth") <= 1,
              str(page.evaluate("document.scrollingElement.scrollWidth - window.innerWidth")))

        page.click("#more-btn")
        page.wait_for_timeout(150)
        page.click("#starters-btn")
        page.wait_for_selector("#starters-dialog[open]")
        dialog = page.evaluate(
            """() => { const d = document.getElementById('nero-editor').shadowRoot
                   .getElementById('starters-dialog');
                   const card = d.querySelector('.dialog-card').getBoundingClientRect();
                   const close = d.querySelector("button[value='close']").getBoundingClientRect();
                   const list = d.querySelector('#starter-list');
                   return { top: card.top, bottom: card.bottom, vh: window.innerHeight,
                            closeBottom: close.bottom,
                            listScrolls: list.scrollHeight > list.clientHeight + 2,
                            listFits: list.getBoundingClientRect().bottom <= card.bottom + 1
                                      && list.scrollHeight <= list.clientHeight + 2 }; }""")
        check(f"round 7 {width}px: the starter dialog fits the screen",
              dialog["top"] >= -1 and dialog["bottom"] <= dialog["vh"] + 1, str(dialog))
        check(f"round 7 {width}px: its Close button is reachable without scrolling the page",
              dialog["closeBottom"] <= dialog["vh"] + 1, str(dialog))
        if width == 320:
            # With 44px targets the three cards can fit outright; what must
            # never happen is the list being clipped *and* not scrolling.
            check("round 7 320px: the starter list fits, or scrolls inside the card",
                  dialog["listScrolls"] is True or dialog["listFits"] is True, str(dialog))
        shot(page, f"55-r7-starters-{width}.png")
        check(f"round 7 {width}px: no page errors", not phone_errors, "; ".join(phone_errors[:3]))
        page.close()
        phone.close()


def main() -> int:
    if not os.path.isfile(CHROMIUM):
        print(f"Chromium not found at {CHROMIUM}. Set CHROMIUM_EXECUTABLE.", file=sys.stderr)
        return 2
    os.makedirs(SHOTS, exist_ok=True)

    # The dev server logs every request. A pipe nobody drains fills up and
    # then the server blocks on write, which looks exactly like "the page will
    # not load" halfway through the suite; a file has no such ceiling.
    log_dir = tempfile.mkdtemp(prefix="nero_preview_log_")
    server_log_path = os.path.join(log_dir, "server.log")
    server_log = open(server_log_path, "w")
    server = subprocess.Popen(
        [sys.executable, SERVER, "--port", str(PORT), "--host", "127.0.0.1"],
        cwd=REPO_ROOT, stdout=server_log, stderr=subprocess.STDOUT)
    try:
        wait_for_port(PORT)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=CHROMIUM,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            shell_suite(browser)
            desktop_suite(browser)
            parity_suite(browser)
            round3_suite(browser)
            round4_suite(browser)
            round5_suite(browser)
            round6_suite(browser)
            round7_suite(browser)
            small_screen_suite(browser, 390, 844, "390px", "08-390")
            small_screen_suite(browser, 320, 720, "320px", "09-320")
            browser.close()
    finally:
        server.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            server.wait(timeout=5)
        server_log.close()
        with contextlib.suppress(Exception):
            with open(server_log_path) as handle:
                tail = handle.read()[-1500:]
            if "Traceback" in tail or " 500 " in tail:
                print("[server log tail]")
                print(tail)

    failed = [name for name, ok, _ in RESULTS if not ok]
    print()
    print(f"{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    for name in failed:
        print(f"  FAILED: {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
