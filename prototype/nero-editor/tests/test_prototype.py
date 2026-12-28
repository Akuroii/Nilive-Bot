#!/usr/bin/env python3
"""Acceptance checks for the Nero message-editor prototype (Playwright).

What this exercises, at 1440 / 390 / 320 px:
  · editing a block inline and seeing the serialized payload change
  · reordering blocks (move up/down)
  · phone tabs: one pane at a time, same scroll position, open block kept
  · refresh: text and attachment bytes restored from IndexedDB
  · the 40-component nested V2 fixture, rendered from its payload
  · Classic → V2 copy: new draft, losses listed, Classic untouched
  · save failure: error banner + Retry
  · no horizontal overflow anywhere

Run (see README for the browser note):

    python prototype/nero-editor/tests/test_prototype.py

Environment:
    CHROMIUM_EXECUTABLE  path to a Chromium binary (default /tmp/chromium)
    NERO_PROTO_PORT      port for the local static server (default 8137)
    NERO_PROTO_SCREENSHOTS  screenshot directory (default docs/nero-editor/screenshots)
"""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
SERVE = os.path.join(REPO_ROOT, "prototype", "nero-editor", "serve.py")
SHOTS = os.environ.get("NERO_PROTO_SCREENSHOTS") or os.path.join(REPO_ROOT, "docs", "nero-editor", "screenshots")
CHROMIUM = os.environ.get("CHROMIUM_EXECUTABLE", "/tmp/chromium")
PORT = int(os.environ.get("NERO_PROTO_PORT", "8137"))
BASE = f"http://127.0.0.1:{PORT}/prototype/nero-editor/index.html"

RESULTS = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))


def wait_for_port(port: int, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with contextlib.closing(socket.socket()) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                with urllib.request.urlopen(BASE, timeout=5) as response:
                    if response.status == 200:
                        return
        time.sleep(0.15)
    raise RuntimeError(f"prototype server did not answer on port {port}")


def shot(page, name: str, selector: str | None = None, full_page: bool = False) -> None:
    # Let the "fixture loaded" toast leave and any pending save land, so the
    # screenshot shows the settled editor rather than a transient state.
    page.wait_for_timeout(2800)
    with contextlib.suppress(Exception):
        page.wait_for_function("window.NeroProto.save().status !== 'saving'", timeout=4000)
    os.makedirs(SHOTS, exist_ok=True)
    path = os.path.join(SHOTS, name)
    if selector:
        page.locator(selector).screenshot(path=path, animations="disabled")
    else:
        page.screenshot(path=path, full_page=full_page, animations="disabled")
    print(f"[shot] {os.path.relpath(path, REPO_ROOT)}")


def fresh(page, query: str = "") -> None:
    """New storage + a clean load: every scenario starts from an empty draft."""
    page.goto(BASE + query)
    page.evaluate("indexedDB.deleteDatabase('nero_proto_editor'); localStorage.clear();")
    page.goto(BASE + query)
    page.wait_for_selector("#palette .palette-btn")
    page.wait_for_function("window.NeroProto && window.NeroProto.save().status !== 'loading'")


def tap(page, selector: str) -> None:
    """Tap like a finger: Playwright's click() scrolls a sticky tab into view,
    which manufactures a scroll event the editor would (correctly) record."""
    rect = page.evaluate(
        """sel => {
            const r = document.querySelector(sel).getBoundingClientRect();
            return { x: r.x + r.width / 2, y: r.y + r.height / 2 };
        }""",
        selector,
    )
    page.mouse.click(rect["x"], rect["y"])


def load_fixture(page, fixture_id: str) -> None:
    page.click("#fixtures-btn")
    page.click(f"[data-fixture='{fixture_id}']")
    page.wait_for_function("window.NeroProto.save().status === 'saved'")


def select_mode(page, mode: str) -> None:
    page.click(f"#mode-{mode}")
    page.wait_for_function("window.NeroProto.save().status !== 'loading'")


def no_horizontal_overflow(page) -> tuple[bool, str]:
    width = page.evaluate("window.innerWidth")
    scroll_width = page.evaluate("document.documentElement.scrollWidth")
    return scroll_width <= width, f"scrollWidth {scroll_width} vs innerWidth {width}"


def desktop_suite(browser) -> None:
    context = browser.new_context(viewport={"width": 1440, "height": 1000})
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
    page.wait_for_function("JSON.stringify(window.NeroProto.payload()).includes('Edited on desktop')")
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
    page.screenshot(path=os.path.join(SHOTS, "02-desktop-role-buttons.png"), full_page=False)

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
    page.evaluate("document.querySelector('.pane-preview').style.maxHeight = 'none'")
    shot(page, "03-desktop-action-menu.png")
    page.evaluate("document.querySelector('.pane-preview').style.maxHeight = ''")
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
    page.evaluate("document.querySelector('.pane-preview').style.maxHeight = 'none'")
    shot(page, "04-desktop-v2-40-components.png")
    page.evaluate("document.querySelector('.pane-preview').style.maxHeight = ''")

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
    page.wait_for_function("JSON.stringify(window.NeroProto.payload()).includes('Nested text edited')")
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
    page.wait_for_function("window.NeroProto.doc().format === 'v2'")
    check("desktop: copy creates a V2 draft",
          page.evaluate("window.NeroProto.doc().format") == "v2")
    select_mode(page, "classic")
    check("desktop: the Classic draft is untouched by the copy",
          page.evaluate("JSON.stringify(window.NeroProto.payload())") == classic_payload)
    page.close()
    context.close()

    # ── failure + restore (own context so storage starts empty) ────
    context = browser.new_context(viewport={"width": 1000, "height": 900})
    page = context.new_page()
    fresh(page, "?failSave=1")
    page.locator(".palette-btn", has_text="Text").click()
    page.locator(".block.is-open textarea").first.fill("this save fails")
    page.wait_for_function("window.NeroProto.save().status === 'error'", timeout=5000)
    check("desktop: failed save shows an error", page.locator("#retry-save").is_visible())
    check("desktop: failed save keeps the editor usable", page.locator("#blocks textarea").count() > 0)
    shot(page, "07-desktop-save-error.png")
    page.click("#retry-save")
    page.wait_for_function("window.NeroProto.save().status === 'saved'", timeout=5000)
    check("desktop: retry saves the draft", page.evaluate("window.NeroProto.save().status") == "saved")
    page.close()
    context.close()


def small_screen_suite(browser, width: int, height: int, label: str, prefix: str) -> None:
    context = browser.new_context(viewport={"width": width, "height": height})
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
    context = browser.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    fresh(page)
    page.locator(".palette-btn", has_text="Text").click()
    page.locator(".block.is-open textarea").first.fill("Survives a reload")
    page.locator(".palette-btn", has_text="Attachments").click()
    page.locator("input[type=file]").first.set_input_files(
        os.path.join(REPO_ROOT, "prototype", "nero-editor", "tests", "fixtures", "pixel.png"))
    page.wait_for_function("window.NeroProto.save().status === 'saved'", timeout=8000)
    page.wait_for_function("window.NeroProto.attachmentBytes() > 0")
    page.reload()
    page.wait_for_function("window.NeroProto.save().status !== 'loading'")
    page.wait_for_function("window.NeroProto.attachmentBytes() > 0")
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

    server = subprocess.Popen([sys.executable, SERVE, "--port", str(PORT)],
                              cwd=REPO_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        wait_for_port(PORT)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=CHROMIUM,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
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
