"""
Real Headless Chromium End-to-End Browser + Runtime Verification for Action Select Menus.

Starts an isolated local Flask server backed by a temporary SQLite database and mocked
Discord HTTP, drives the real `/embed-builder` UI in headless Chromium via Playwright,
and then runs the real `cogs.action_menus` and `cogs.reactionroles` runtime against the
exact SQLite database populated by the browser session.

Verifies all 12 end-to-end steps:
  1. Open /embed-builder in real Chromium (0 page errors, 0 failed CSRF/guild requests).
  2. Create an Action Set via the compact modal.
  3. Add multiple ordered send_message actions (Private + Public + Allow Role Mentions).
  4. Save it (verifying X-CSRF-Token and X-Guild-ID headers on real browser fetch).
  5. Create an Action Select Menu.
  6. Connect multiple options to distinct Action Sets (including inline "+ New" Action Set creation
     and editing an Action Set, plus delete + 409 force-delete + portable import CSRF checks).
  7. Save and reload the template through the Dashboard UI.
  8. Publish through the Dashboard UI (#eb-send-btn) using mocked Discord HTTP.
  9. Verify the persisted guild_settings_kv binding and patched act_sel_{msg_id}_{row_idx} custom IDs.
 10. Verify selecting each option executes ONLY its mapped Action Set (ordered response+followup,
     mention safety, and forged same-guild custom_id rejection).
 11. Verify persistence & execution after simulated bot restart (ActionMenus.restore_views).
 12. Verify Role Select Menus still work independently (no cross-contamination).
"""

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Isolated temp DB before importing database/dashboard
_TEMP_DIR = tempfile.TemporaryDirectory(prefix="nilive_action_e2e_")
DB_FILE = Path(_TEMP_DIR.name) / "e2e_action_menus.db"
os.environ.update(
    DATABASE_PATH=str(DB_FILE),
    NERO_ENVIRONMENT="production",
    DASHBOARD_TESTING="1",
    DASHBOARD_FORCE_HTTP="1",
    OWNER_ID="999999999",
    SECRET_KEY="e2e-action-menus-scratch-secret-0123456789",
    DISCORD_TOKEN="x" * 20 + "." + "x" * 20 + "." + "x" * 20,
    DASHBOARD_DEMO_LOGIN="0",
)

import discord  # noqa: E402
from flask import redirect, request as flask_request, session as flask_session  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402
import database  # noqa: E402
import dashboard.app as dash  # noqa: E402
from utils.action_menus import get_published_action_menu_binding  # noqa: E402
from cogs.action_menus import ActionMenus, ActionSelect  # noqa: E402
from cogs.reactionroles import handle_role_toggle  # noqa: E402

assert Path(database.DB_PATH) == DB_FILE, "Refusing to run E2E against non-temp DB"

GUILD_ID = 8101
USER_ID = 8201
CHANNEL_ID = "50001"
PUBLISHED_MSG_ID = 990001
CSRF_TOKEN = "real-browser-csrf-token-8821"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_interaction(*, guild_id, message_id, custom_id, selected_value):
    ix = MagicMock(spec=discord.Interaction)
    ix.guild_id = guild_id
    ix.guild = MagicMock()
    ix.guild.id = guild_id
    ix.channel_id = int(CHANNEL_ID)
    ix.message = MagicMock()
    ix.message.id = message_id

    member = MagicMock(spec=discord.Member)
    member.id = 44444
    member.roles = []
    member.premium_since = None
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    ix.user = member

    ix.type = discord.InteractionType.component
    ix.data = {"custom_id": custom_id, "component_type": 3, "values": [selected_value]}

    sent = []
    responded = {"done": False}
    response = MagicMock()
    response.is_done = MagicMock(side_effect=lambda: responded["done"])

    async def _resp_send(content=None, *, ephemeral=False, allowed_mentions=None, **kwargs):
        assert not responded["done"], "Duplicate initial response"
        responded["done"] = True
        sent.append({"via": "response", "content": content, "ephemeral": ephemeral, "allowed_mentions": allowed_mentions})

    response.send_message = AsyncMock(side_effect=_resp_send)
    ix.response = response

    followup = MagicMock()

    async def _fu_send(content=None, *, ephemeral=False, allowed_mentions=None, **kwargs):
        assert responded["done"], "Followup before response"
        sent.append({"via": "followup", "content": content, "ephemeral": ephemeral, "allowed_mentions": allowed_mentions})

    followup.send = AsyncMock(side_effect=_fu_send)
    ix.followup = followup
    ix._sent = sent
    return ix


def _build_playwright_driver_js(base_url: str) -> str:
    return r"""
const assert = require('assert');
let pw, launchOpts;
try {
  pw = require('playwright').chromium;
  launchOpts = { headless: true, args: ['--no-sandbox', '--disable-setuid-sandbox'] };
} catch (_) {
  const sp = require('@sparticuz/chromium');
  const spChrom = sp.default || sp;
  pw = require('playwright-core').chromium;
  launchOpts = { headless: true, _spChrom: spChrom };
}

const BASE_URL = """ + json.dumps(base_url) + r""";

(async () => {
  if (launchOpts._spChrom) {
    const execPath = await launchOpts._spChrom.executablePath();
    launchOpts = {
      headless: true,
      executablePath: execPath,
      args: [...launchOpts._spChrom.args, '--no-sandbox'],
    };
  }
  const browser = await pw.launch(launchOpts);
  const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
  const page = await context.newPage();

  const pageErrors = [];
  const failedApiResponses = [];
  await page.route('**/*', route => {
    const url = route.request().url();
    if (url.startsWith(BASE_URL) || url.startsWith('data:') || url.startsWith('blob:')) {
      return route.continue();
    }
    return route.abort();
  });
  page.on('pageerror', err => pageErrors.push(err.message));
  page.on('response', res => {
    const url = res.url();
    if (url.includes('/api/embedbuilder/') && res.status() >= 400 && res.status() !== 409) {
      failedApiResponses.push(`${res.status()} ${res.request().method()} ${url}`);
    }
  });

  // Step 1: Authenticate & open /embed-builder
  await page.goto(`${BASE_URL}/__test_login`, { waitUntil: 'domcontentloaded' });
  await page.waitForSelector('#eb-action-menus-card', { timeout: 15000 });
  await page.waitForSelector('#eb-new-action-set-btn', { timeout: 15000 });
  // Wait for initial loadActionSets + channels
  await page.waitForTimeout(500);
  console.log('BROWSER STEP 1 OK: /embed-builder loaded cleanly');

  // Step 2 & 3 & 4: Create Action Set A via compact modal with 2 ordered messages (Private + Public with role mentions)
  await page.click('#eb-new-action-set-btn');
  await page.waitForSelector('#eb-action-set-modal', { state: 'visible' });
  await page.fill('#eb-as-name', 'Welcome Guide');
  await page.fill('.eb-as-step-msg[data-step-idx="0"]', 'Step 1 Private Guide');
  await page.click('#eb-as-add-action-btn');
  await page.fill('.eb-as-step-msg[data-step-idx="1"]', 'Step 2 Public Ping <@&88001> @everyone');
  await page.selectOption('.eb-as-step-public[data-step-idx="1"]', '1');
  await page.check('.eb-as-step-role-mentions[data-step-idx="1"]');
  await page.click('#eb-as-save-btn');
  await page.waitForSelector('#eb-action-set-modal', { state: 'hidden', timeout: 10000 });
  await page.waitForSelector('.eb-as-chip:has-text("Welcome Guide")', { timeout: 10000 });
  console.log('BROWSER STEPS 2-4 OK: Created Action Set A ("Welcome Guide", 2 messages) via real modal');

  // Edit Action Set A via chip click (verifies PUT with CSRF + X-Guild-ID)
  await page.click('.eb-as-chip:has-text("Welcome Guide")');
  await page.waitForSelector('#eb-action-set-modal', { state: 'visible' });
  await page.fill('#eb-as-name', 'Welcome Guide v2');
  await page.click('#eb-as-save-btn');
  await page.waitForSelector('#eb-action-set-modal', { state: 'hidden', timeout: 10000 });
  await page.waitForSelector('.eb-as-chip:has-text("Welcome Guide v2")', { timeout: 10000 });
  console.log('BROWSER EDIT OK: Updated Action Set A via PUT');

  // Create a temporary Action Set and delete it via modal (verifies DELETE with CSRF + X-Guild-ID)
  await page.click('#eb-new-action-set-btn');
  await page.waitForSelector('#eb-action-set-modal', { state: 'visible' });
  await page.fill('#eb-as-name', 'Temp To Delete');
  await page.fill('.eb-as-step-msg[data-step-idx="0"]', 'Will be deleted');
  await page.click('#eb-as-save-btn');
  await page.waitForSelector('#eb-action-set-modal', { state: 'hidden', timeout: 10000 });
  await page.click('.eb-as-chip:has-text("Temp To Delete")');
  await page.waitForSelector('#eb-as-delete-btn', { state: 'visible' });
  await page.click('#eb-as-delete-btn');
  await page.waitForSelector('#confirm-modal.open, #confirm-modal[style*="flex"], #confirm-ok, .modal-confirm-ok, button:has-text("Confirm")', { timeout: 5000 }).catch(() => {});
  // Click the confirmation button inside Nero's showConfirm dialog
  const confirmOk = page.locator('#confirm-ok, #eb-confirm-ok, .confirm-modal-ok, .modal button.btn-danger, .modal button.btn-primary').last();
  await confirmOk.click();
  await page.waitForSelector('.eb-as-chip:has-text("Temp To Delete")', { state: 'detached', timeout: 10000 });
  console.log('BROWSER DELETE OK: Deleted unreferenced Action Set via DELETE');

  // Step 5: Add message content + Action Select Menu
  await page.fill('#eb-content', 'Pick a server resource below!');
  await page.click('#eb-add-action-select-btn');
  await page.waitForSelector('.eb-action-card[data-act-menu-idx="0"]', { timeout: 10000 });
  await page.fill('.eb-act-menu-placeholder[data-menu-idx="0"]', 'Choose a topic...');
  console.log('BROWSER STEP 5 OK: Added Action Select Menu');

  // Step 6a: Add Option 1 mapped to Action Set A ("Welcome Guide v2")
  await page.fill('#eb-act-opt-label-0', 'Read Guide');
  await page.fill('#eb-act-opt-emoji-0', '📘');
  await page.fill('#eb-act-opt-desc-0', 'Multi-step server guide');
  const setAVal = await page.locator('#eb-act-opt-set-0 option:has-text("Welcome Guide v2")').getAttribute('value');
  assert.ok(setAVal, 'Expected Welcome Guide v2 in option select');
  await page.selectOption('#eb-act-opt-set-0', setAVal);
  await page.click('.eb-act-opt-save-btn[data-menu-idx="0"]');
  await page.waitForSelector('.eb-select-opt-label:has-text("Read Guide")', { timeout: 10000 });

  // Step 6b: Create Action Set B INLINE from inside the option form ("+ New"), verify auto-selected & add Option 2!
  await page.fill('#eb-act-opt-label-0', 'Support Desk');
  await page.fill('#eb-act-opt-emoji-0', '🛠️');
  await page.fill('#eb-act-opt-desc-0', 'Contact staff');
  await page.click('.eb-act-inline-new-set[data-menu-idx="0"]');
  await page.waitForSelector('#eb-action-set-modal', { state: 'visible' });
  await page.fill('#eb-as-name', 'Support Reply');
  await page.fill('.eb-as-step-msg[data-step-idx="0"]', 'Open a ticket in #support.');
  await page.click('#eb-as-save-btn');
  await page.waitForSelector('#eb-action-set-modal', { state: 'hidden', timeout: 10000 });
  // Verify inline draft inputs were preserved and newly created set was auto-selected!
  const preservedLabel = await page.inputValue('#eb-act-opt-label-0');
  const autoSelectedSet = await page.inputValue('#eb-act-opt-set-0');
  assert.strictEqual(preservedLabel, 'Support Desk', 'Inline option label should be preserved');
  assert.ok(autoSelectedSet && autoSelectedSet !== setAVal, 'Newly created Action Set should be auto-selected');
  await page.click('.eb-act-opt-save-btn[data-menu-idx="0"]');
  await page.waitForSelector('.eb-select-opt-label:has-text("Support Desk")', { timeout: 10000 });

  // Verify Live Discord Preview shows the Action Select Menu distinctly
  const previewHtml = await page.locator('#eb-preview').innerHTML();
  assert.ok(previewHtml.includes('eb-comp-select-action'), 'Preview missing Action Select Menu class');
  assert.ok(previewHtml.includes('Choose a topic...'), 'Preview missing placeholder');
  assert.ok(previewHtml.includes('Read Guide'), 'Preview missing option 1');
  assert.ok(previewHtml.includes('Support Desk'), 'Preview missing option 2');
  console.log('BROWSER STEP 6 OK: Connected 2 options to distinct Action Sets (including inline + New) & verified preview');

  // Step 7: Save Template, clear studio state, reload template and verify restoration
  await page.fill('#eb-template-name', 'e2e_action_tpl');
  await page.click('#eb-save-template-btn');
  await page.waitForTimeout(500);
  await page.selectOption('#eb-template-select', 'e2e_action_tpl');
  // Remove menu in memory first, then click Load Template to prove true round-trip reload!
  await page.click('.eb-act-menu-del[data-menu-idx="0"]');
  await page.waitForSelector('.eb-action-card', { state: 'detached', timeout: 5000 });
  await page.click('#eb-load-template-btn');
  await page.waitForSelector('.eb-select-opt-label:has-text("Read Guide")', { timeout: 10000 });
  await page.waitForSelector('.eb-select-opt-label:has-text("Support Desk")', { timeout: 10000 });
  console.log('BROWSER STEP 7 OK: Saved and reloaded template with Action Select Menu & options');

  // Step 8: Publish via #eb-send-btn (select channel, click send, confirm)
  await page.evaluate((chId) => {
    const sel = document.getElementById('eb-send-channel');
    if (sel && !Array.from(sel.options).some(o => o.value === chId)) {
      const opt = document.createElement('option');
      opt.value = chId;
      opt.textContent = '#announcements';
      sel.appendChild(opt);
    }
    if (sel) sel.value = chId;
  }, '50001');
  await page.click('#eb-send-btn');
  await page.waitForTimeout(200);
  await confirmOk.click();
  await page.waitForFunction(() => {
    const el = document.getElementById('eb-status');
    return el && el.textContent && el.textContent.includes('Sent!');
  }, { timeout: 10000 });
  console.log('BROWSER STEP 8 OK: Published Action Select Menu message via Dashboard UI');

  // Verify 409 force-delete protection on a LIVE referenced Action Set ("Support Reply") + force delete cancel/confirm
  // (We test force-delete on a separate live set? No, keep both sets intact for runtime steps 10-11, test 409 without confirming force!)
  await page.waitForTimeout(300);
  await page.click('.eb-as-chip:has-text("Support Reply")');
  await page.waitForSelector('#eb-as-delete-btn', { state: 'visible' });
  await page.click('#eb-as-delete-btn');
  await page.waitForTimeout(200);
  await confirmOk.click(); // First confirm -> triggers DELETE -> backend returns 409 requires_force -> second confirm appears!
  await page.waitForTimeout(400);
  // Cancel the second confirm so Support Reply stays alive for runtime Steps 10-11!
  const confirmCancel = page.locator('.modal button.btn-secondary').last();
  await confirmCancel.click();
  await page.click('#eb-as-modal-close');
  console.log('BROWSER 409 GUARD OK: Deleting a live referenced Action Set triggered 409 force-confirm prompt');

  // Verify JSON Bridge Portable Import CSRF flow: import a Studio JSON with a brand-new portable Action Set & click "Import to This Server"
  const portableJson = JSON.stringify({
    content: 'Portable test',
    action_select_menus: [{
      placeholder: 'Portable Menu',
      options: [{ label: 'Imported Opt', value: 'imp_opt', action_set_id: 'as_foreign_999' }]
    }],
    action_sets: [{
      id: 'as_foreign_999',
      name: 'Imported Portable Set',
      actions: [{ type: 'send_message', message: 'Hello from imported set!', public: false, allow_role_mentions: false }]
    }]
  });
  await page.click('#eb-json-bridge-btn');
  await page.waitForSelector('#eb-json-modal', { state: 'visible' });
  await page.fill('#eb-json-input', portableJson);
  await page.dispatchEvent('#eb-json-input', 'input');
  await page.click('#eb-json-apply-btn');
  await page.waitForTimeout(200);
  await confirmOk.click(); // confirm replace studio
  await page.waitForSelector('#eb-portable-sets-banner', { state: 'visible', timeout: 10000 });
  await page.click('#eb-import-portable-sets-btn');
  await page.waitForSelector('.eb-as-chip:has-text("Imported Portable Set")', { timeout: 10000 });
  console.log('BROWSER PORTABLE IMPORT OK: Imported portable Action Set to server with CSRF + X-Guild-ID');

  // Also publish this portable menu so "Imported Portable Set" is live-referenced, then exercise real Force Delete (?force=1) from the browser!
  await page.evaluate((chId) => {
    const sel = document.getElementById('eb-send-channel');
    if (sel) sel.value = chId;
  }, '50001');
  await page.click('#eb-send-btn');
  await page.waitForTimeout(200);
  await confirmOk.click();
  await page.waitForFunction(() => {
    const el = document.getElementById('eb-status');
    return el && el.textContent && el.textContent.includes('Sent!');
  }, { timeout: 10000 });
  await page.waitForTimeout(300);
  await page.click('.eb-as-chip:has-text("Imported Portable Set")');
  await page.waitForSelector('#eb-as-delete-btn', { state: 'visible' });
  await page.click('#eb-as-delete-btn');
  await page.waitForTimeout(200);
  await confirmOk.click(); // 1st confirm -> 409 Conflict requires_force
  await page.waitForTimeout(400);
  await confirmOk.click(); // 2nd confirm -> DELETE ?force=1 -> 200 OK!
  await page.waitForSelector('.eb-as-chip:has-text("Imported Portable Set")', { state: 'detached', timeout: 10000 });
  console.log('BROWSER FORCE DELETE OK: Confirmed 409 -> ?force=1 delete via real browser with CSRF + X-Guild-ID');

  // Final assertions: 0 page errors, 0 unexpected 4xx/5xx API errors
  assert.strictEqual(pageErrors.length, 0, `Page errors occurred: ${JSON.stringify(pageErrors)}`);
  assert.strictEqual(failedApiResponses.length, 0, `Failed API calls: ${JSON.stringify(failedApiResponses)}`);

  await browser.close();
  console.log('ALL BROWSER E2E CHECKS PASSED (0 page errors, 0 CSRF/guild errors)');
})().catch(err => {
  console.error('BROWSER E2E FAILED:', err);
  process.exit(1);
});
"""


async def _run_e2e():
    # Initialize isolated temp DB and seed owner user
    await database.init_db()
    import sqlite3
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO dashboard_users (guild_id, user_id, permission_level, enabled) "
            "VALUES (?, ?, 'owner', 1)",
            (GUILD_ID, USER_ID),
        )
        conn.commit()

    app = dash.app
    app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)

    # Record every API request's security headers to prove real browser CSRF + X-Guild-ID compliance
    observed_api_requests = []

    @app.before_request
    def _audit_test_headers():
        if flask_request.path.startswith("/api/embedbuilder/"):
            observed_api_requests.append({
                "method": flask_request.method,
                "path": flask_request.path,
                "query": flask_request.query_string.decode("utf-8", errors="ignore"),
                "csrf": flask_request.headers.get("X-CSRF-Token"),
                "guild": flask_request.headers.get("X-Guild-ID"),
            })

    @app.route("/__test_login")
    def _test_login():
        flask_session.clear()
        flask_session.update(
            user={"id": str(USER_ID), "username": "E2EOwner", "avatar": None},
            guild_id=GUILD_ID,
            expires_at=time.time() + 7200,
            csrf_token=CSRF_TOKEN,
        )
        return redirect("/embed-builder")

    # Mock Discord HTTP inside the server process
    discord_posts = []
    discord_patches = []
    post_msg_ids = [str(PUBLISHED_MSG_ID), str(PUBLISHED_MSG_ID + 2)]

    def _fake_get(url, headers=None, timeout=None, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        if "/channels/" in url:
            ch_id = url.rstrip("/").split("/")[-1]
            resp.json.return_value = {"id": ch_id, "guild_id": str(GUILD_ID), "type": 0, "name": "announcements"}
        elif url.endswith("/channels"):
            resp.json.return_value = [{"id": CHANNEL_ID, "name": "announcements", "type": 0, "position": 0}]
        elif url.endswith("/roles"):
            resp.json.return_value = [{"id": "88001", "name": "Members", "position": 1, "color": 0, "managed": False}]
        elif url.endswith("/emojis"):
            resp.json.return_value = []
        else:
            resp.json.return_value = {}
        return resp

    def _fake_post(url, headers=None, json=None, data=None, files=None, timeout=None):
        payload = json if json is not None else __import__("json").loads(data["payload_json"])
        msg_id = post_msg_ids[min(len(discord_posts), len(post_msg_ids) - 1)]
        discord_posts.append({"url": url, "payload": payload, "msg_id": msg_id})
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"id": msg_id, "channel_id": CHANNEL_ID}
        return resp

    def _fake_patch(url, headers=None, json=None, timeout=None):
        discord_patches.append({"url": url, "payload": json})
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"id": url.rstrip("/").split("/")[-1]}
        return resp

    port = _find_free_port()
    server = make_server("127.0.0.1", port, app, threaded=True)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)

    driver_js_path = Path(_TEMP_DIR.name) / "driver.js"
    driver_js_path.write_text(_build_playwright_driver_js(f"http://127.0.0.1:{port}"), encoding="utf-8")

    try:
        with patch("dashboard.api.embedbuilder._req.get", side_effect=_fake_get), \
             patch("dashboard.api.embedbuilder._req.post", side_effect=_fake_post), \
             patch("dashboard.api.embedbuilder._req.patch", side_effect=_fake_patch), \
             patch("requests.get", side_effect=_fake_get):
            server_thread.start()

            env = os.environ.copy()
            if os.path.isdir("/tmp/al2023_libs/lib"):
                env["LD_LIBRARY_PATH"] = "/tmp/al2023_libs/lib" + (
                    ":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else ""
                )
            if os.path.isdir("/tmp/pw_test/node_modules"):
                env["NODE_PATH"] = "/tmp/pw_test/node_modules" + (
                    ":" + env["NODE_PATH"] if env.get("NODE_PATH") else ""
                )
            proc = subprocess.run(
                ["node", str(driver_js_path)],
                env=env,
                capture_output=True,
                text=True,
                timeout=90,
            )
            print(proc.stdout)
            if proc.stderr:
                print(proc.stderr, file=sys.stderr)
            assert proc.returncode == 0, f"Playwright browser driver failed with exit code {proc.returncode}"
    finally:
        server.shutdown()
        server_thread.join(timeout=5)

    # Verify EVERY mutation request from the real browser carried exact X-CSRF-Token & X-Guild-ID!
    mutations = [r for r in observed_api_requests if r["method"] in ("POST", "PUT", "DELETE")]
    assert len(mutations) >= 10, f"Expected >= 10 real browser mutations, got {mutations}"
    assert any(r["method"] == "POST" and r["path"] == "/api/embedbuilder/action-sets" for r in mutations)
    assert any(r["method"] == "PUT" and r["path"].startswith("/api/embedbuilder/action-sets/") for r in mutations)
    assert any(r["method"] == "DELETE" and "force=1" not in r["query"] for r in mutations)
    assert any(r["method"] == "DELETE" and "force=1" in r["query"] for r in mutations), f"Missing force=1 DELETE in {mutations}"
    for req in mutations:
        assert req["csrf"] == CSRF_TOKEN, f"Missing/wrong X-CSRF-Token on {req}"
        assert req["guild"] == str(GUILD_ID), f"Missing/wrong X-Guild-ID on {req}"
    print(f"SECURITY HEADER CHECK OK: All {len(mutations)} browser mutation requests (Create, Update, Delete, Force Delete, Import, Template Save, Send) carried valid X-CSRF-Token & X-Guild-ID")

    # Step 9: Verify Discord HTTP payloads & persisted SQLite binding
    assert len(discord_posts) == 2, f"Expected 2 Discord POSTs, got {len(discord_posts)}"
    for dp in discord_posts:
        assert "flags" not in dp["payload"], "Must never send Components V2 flags"
    assert len(discord_patches) == 2, f"Expected 2 Discord PATCHes, got {len(discord_patches)}"
    patched_comps = discord_patches[0]["payload"]["components"]
    assert len(patched_comps) == 1
    assert patched_comps[0]["components"][0]["custom_id"] == f"act_sel_{PUBLISHED_MSG_ID}_0"

    binding = await get_published_action_menu_binding(GUILD_ID, PUBLISHED_MSG_ID)
    assert binding is not None, "Published Action Menu binding not found in guild_settings_kv"
    assert binding["menus"][0]["custom_id"] == f"act_sel_{PUBLISHED_MSG_ID}_0"
    opts = binding["menus"][0]["options"]
    assert [o["label"] for o in opts] == ["Read Guide", "Support Desk"]
    print(f"STEP 9 OK: Binding persisted in guild_settings_kv with custom_id=act_sel_{PUBLISHED_MSG_ID}_0")

    # Step 10 & 11: Simulate bot restart -> ActionMenus.restore_views() -> verify each option & forged custom_id
    fake_bot = MagicMock()
    registered = []
    fake_bot.add_view = MagicMock(side_effect=lambda v, *, message_id=None: registered.append((v, message_id)))
    cog = ActionMenus(fake_bot)
    stats = await cog.restore_views()
    assert stats == {"restored_messages": 2, "restored_menus": 2, "skipped_malformed": 0}, stats
    view = next(v for v, _ in registered if v.message_id == PUBLISHED_MSG_ID)
    msg_arg = next(m for v, m in registered if v.message_id == PUBLISHED_MSG_ID)
    assert msg_arg is None and view.timeout is None
    select_item = view.children[0]
    assert isinstance(select_item, ActionSelect)

    # Select Option 1 ("read_guide") -> runs ONLY Action Set A (2 messages: private response + public followup with role mentions ON, everyone OFF)
    opt1_val = opts[0]["value"]
    ix1 = _make_interaction(guild_id=GUILD_ID, message_id=PUBLISHED_MSG_ID, custom_id=select_item.custom_id, selected_value=opt1_val)
    select_item._values = [opt1_val]
    await select_item.callback(ix1)
    assert len(ix1._sent) == 2, ix1._sent
    assert ix1._sent[0]["via"] == "response" and ix1._sent[0]["ephemeral"] is True
    assert ix1._sent[0]["content"] == "Step 1 Private Guide"
    assert ix1._sent[0]["allowed_mentions"].everyone is False and ix1._sent[0]["allowed_mentions"].roles is False
    assert ix1._sent[1]["via"] == "followup" and ix1._sent[1]["ephemeral"] is False
    assert ix1._sent[1]["content"] == "Step 2 Public Ping <@&88001> @everyone"
    assert ix1._sent[1]["allowed_mentions"].everyone is False and ix1._sent[1]["allowed_mentions"].roles is True
    ix1.user.add_roles.assert_not_awaited()
    ix1.user.remove_roles.assert_not_awaited()

    # Select Option 2 ("support_desk") -> runs ONLY Action Set B
    opt2_val = opts[1]["value"]
    ix2 = _make_interaction(guild_id=GUILD_ID, message_id=PUBLISHED_MSG_ID, custom_id=select_item.custom_id, selected_value=opt2_val)
    select_item._values = [opt2_val]
    await select_item.callback(ix2)
    assert len(ix2._sent) == 1 and ix2._sent[0]["content"] == "Open a ticket in #support." and ix2._sent[0]["ephemeral"] is True

    # Forged/reused custom_id on ANOTHER message in the SAME guild -> rejected ephemerally!
    ix_forged = _make_interaction(guild_id=GUILD_ID, message_id=PUBLISHED_MSG_ID + 55, custom_id=select_item.custom_id, selected_value=opt1_val)
    select_item._values = [opt1_val]
    await select_item.callback(ix_forged)
    assert len(ix_forged._sent) == 1 and ix_forged._sent[0]["ephemeral"] is True
    assert "Step 1 Private Guide" not in ix_forged._sent[0]["content"]
    print("STEPS 10-11 OK: Post-restart restore, distinct Action Set execution, mention safety, and forged custom_id rejection verified")

    # Step 12: Verify Role Select Menus remain completely independent
    with sqlite3.connect(DB_FILE) as conn:
        rr_count = conn.execute("SELECT COUNT(*) FROM reaction_role_selects").fetchone()[0]
        assert rr_count == 0, "Action Select Menu publish must never write to reaction_role_selects"
        conn.execute(
            "INSERT INTO reaction_role_selects (message_id, channel_id, guild_id, custom_id, placeholder, row_index) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (990002, int(CHANNEL_ID), GUILD_ID, "rr_sel_990002_0", "Pick Role", 0),
        )
        conn.commit()
    ix_role = _make_interaction(guild_id=GUILD_ID, message_id=990002, custom_id="rr_sel_990002_0", selected_value="88001")
    role_obj = MagicMock(spec=discord.Role)
    role_obj.id = 88001
    role_obj.name = "Members"
    role_obj.position = 1
    ix_role.guild.get_role = MagicMock(return_value=role_obj)
    with patch("cogs.reactionroles.check_bot_role_position", return_value=(True, "")):
        await handle_role_toggle(
            interaction=ix_role,
            message_id=990002,
            role_id=88001,
            booster_only=False,
            required_role_id=None,
            exclusive=False,
            max_roles=0,
            require_confirmation=False,
        )
    ix_role.user.add_roles.assert_awaited_once()
    print("STEP 12 OK: Role Select Menus operate independently with zero interference")
    print("\nALL 12 END-TO-END BROWSER + RUNTIME STEPS PASSED!")


if __name__ == "__main__":
    asyncio.run(_run_e2e())
