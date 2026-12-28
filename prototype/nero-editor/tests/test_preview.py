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
import os
import socket
import subprocess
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
    page.wait_for_selector("#palette .palette-btn")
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


def load_fixture(page, fixture_id: str) -> None:
    page.click("#fixtures-btn")
    page.click(f"[data-fixture='{fixture_id}']")
    wait_expr(page, "window.NeroProto.save().status === 'saved'")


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
    page.wait_for_selector("#palette .palette-btn")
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
    page.wait_for_selector("#palette .palette-btn")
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
    labels = body.locator(".field-label").all_inner_texts()
    needed = ["Panel mode", "Max roles", "Label", "Role", "Style", "Emoji", "Required role", "Expiry (days)"]
    check("desktop: role-button block exposes every setting",
          all(any(item == want for item in labels) for want in needed), str(labels))
    check("desktop: boosters-only checkbox present", body.locator("text=Boosters only").count() > 0)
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
        page.locator(".palette-btn", has_text="Separator").click()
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
    page.locator(".palette-btn", has_text="Text").click()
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
    page.locator(".palette-btn", has_text="Text").click()
    page.locator(".block.is-open textarea").first.fill("Survives a reload")
    page.locator(".palette-btn", has_text="Attachments").click()
    page.locator("input[type=file]").first.set_input_files(PIXEL)
    wait_expr(page, "window.NeroProto.save().status === 'saved'", timeout=8000)
    wait_expr(page, "window.NeroProto.attachmentBytes() > 0")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#palette .palette-btn")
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


def main() -> int:
    if not os.path.isfile(CHROMIUM):
        print(f"Chromium not found at {CHROMIUM}. Set CHROMIUM_EXECUTABLE.", file=sys.stderr)
        return 2
    os.makedirs(SHOTS, exist_ok=True)

    server = subprocess.Popen(
        [sys.executable, SERVER, "--port", str(PORT), "--host", "127.0.0.1"],
        cwd=REPO_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        wait_for_port(PORT)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=CHROMIUM,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            shell_suite(browser)
            desktop_suite(browser)
            small_screen_suite(browser, 390, 844, "390px", "08-390")
            small_screen_suite(browser, 320, 720, "320px", "09-320")
            browser.close()
    finally:
        server.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            server.wait(timeout=5)

    failed = [name for name, ok, _ in RESULTS if not ok]
    print()
    print(f"{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    for name in failed:
        print(f"  FAILED: {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
