from pathlib import Path
import ast
import json
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / "dashboard/templates/manage/commands.html").read_text()
BACKEND = (ROOT / "dashboard/utils/discord_command_permissions.py").read_text()
CSS = (ROOT / "dashboard/static/css/command-manager.css").read_text()


def _function_source(name, next_name):
    start = TEMPLATE.index(f"function {name}(")
    end = TEMPLATE.index(f"function {next_name}(", start)
    return TEMPLATE[start:end]


def _category_d_caveats():
    tree = ast.parse(BACKEND)
    value = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "CATEGORY_D_CAVEATS"
    )
    return value


def _backend_error_messages():
    """Parse COMMAND_ACCESS_USER_MESSAGES out of the backend source (no import)."""
    tree = ast.parse(BACKEND)
    value = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "COMMAND_ACCESS_USER_MESSAGES"
    )
    return value


# ── JavaScript behaviour harness ─────────────────────────────────────────────
# The real template script is an IIFE full of Jinja, so the behaviour tests
# extract the Jinja-free access-policy functions and run them against a minimal
# DOM stub. This exercises actual control flow, not source-string ordering.
_ACCESS_BLOCK_START = "function accessHeaders("
_ACCESS_BLOCK_END = "async function toggleCmd("


def _access_js_block():
    start = TEMPLATE.index(_ACCESS_BLOCK_START)
    end = TEMPLATE.index(_ACCESS_BLOCK_END, start)
    return TEMPLATE[start:end]


_HARNESS = r"""
const __registry = {};
class __El {
  constructor(id) {
    this.id = id; this._options = []; this._value = ''; this.textContent = '';
    this.disabled = false; this.hidden = false; this.className = '';
    this.dataset = {}; this.style = {}; this.onchange = null; this.attributes = {};
    this.classList = { add: c => { this.className = (this.className + ' ' + c).trim(); }, remove: () => {} };
  }
  set innerHTML(v) { this._options = []; }
  get innerHTML() { return ''; }
  appendChild(o) { this._options.push(o); }
  append(...kids) { this._options.push(...kids); }
  replaceChildren() { this._options = []; }
  setAttribute(k, v) { this.attributes[k] = v; }
  getAttribute(k) { return this.attributes[k]; }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener() {}
  querySelector() { return null; }
  get selectedOptions() { return this._options.filter(o => o.selected); }
  set value(v) { this._value = this._options.some(o => o.value === v) ? v : ''; }
  get value() { return this._value; }
}
class __Opt {
  constructor() {
    this.value = ''; this.textContent = ''; this.selected = false; this.tagName = 'OPTION';
    this.dataset = {}; this.style = {}; this.className = ''; this.hidden = false;
    this.setAttribute = () => {}; this.appendChild = () => {}; this.append = () => {};
  }
}
const __box = { dataset: { accessCommand: 'give' } };
const document = {
  getElementById: id => __registry[id] || (__registry[id] = new __El(id)),
  createElement: () => new __Opt(),
  querySelectorAll: sel => (sel === '[data-access-command]' ? [__box] : []),
  addEventListener: () => {},
};
const window = { __GUILD_ID__: '222222222222222222', __ACCESS_ERROR_MESSAGES__: {}, __RESTRICTION_REASON_LABELS__: {},
  __POLICY_KIND_LABELS__: {}, __SYNC_STATUS_LABELS__: {}, __INHERITED_RESTRICTION_LABELS__: {} };
const __state = { posts: [], getResponse: null, postMode: 'stepup', getMode: 'ok' };
const fetch = async (url, init) => {
  const u = String(url);
  if (u.includes('/api/commands/access/') && init && init.method === 'POST') {
    __state.posts.push(JSON.parse(init.body));
    if (__state.postMode === 'success') {
      return { ok: true, status: 200, json: async () => ({ success: true }) };
    }
    if (__state.postMode === 'conflict') {
      return { ok: false, status: 409, json: async () => ({ success: false, code: 'command_access_conflict', error: 'Access changed elsewhere.' }) };
    }
    return { ok: false, status: 403, json: async () => ({ success: false, code: 'oauth_step_up_required', error: 'Additional Discord authorization is required.', step_up_oauth_url: '/auth/discord/command-permissions' }) };
  }
  if (u.includes('/api/commands/access') || u.includes('/api/commands/groups')) {
    if (__state.getMode === 'http') {
      return { ok: false, status: 500, json: async () => ({ code: 'discord_network_error', error: 'A network error occurred while contacting Discord.' }) };
    }
    if (__state.getMode === 'malformed') {
      return { ok: true, status: 200, json: async () => ({}) };
    }
    if (__state.getMode === 'throw') throw new Error('transport failure');
    return { ok: true, status: 200, json: async () => __state.getResponse };
  }
  if (u.includes('/api/guild/roles')) {
    return { ok: true, status: 200, json: async () => ({ results: [] }) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};
const confirm = () => true;
// Defined later in the real script; the harness only needs them to exist.
const updateStatsCounts = () => {};
const filterCommands = () => {};
"""


def _run_access_js(assertions, setup=""):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not available for UI helper behavior tests")
    script = (
        "const _accessState = new Map(); let _accessRolesById = {};\n"
        + _access_js_block()
        + "\n"
        + _HARNESS
        + "\n"
        + setup
        + "\n"
        + "globalThis.__api = {accessMessage, accessModeLabel, accessDefaultLabel, "
        "accessDefaultDetail, restrictionLabel, effectiveRestrictionLabel, "
        "setRowRestriction, applyEffectiveRestrictions, "
            "renderAccessPolicy, renderUnregisteredAccessState, renderAccessStepUp, "
            "renderAccessUnavailable, setAccessLoadStatus, "
        "saveAccessPolicy, restorePendingAccessSelection, accessAppLevelConflictDetail, "
        "loadAccessPolicies, refreshAccessPolicy, _accessState, ACCESS_MODE_DEFAULT_VALUE, "
        "setRoles: r => { _accessRolesById = r; }, el: id => document.getElementById(id), "
        "state: __state};\n"
        + "const A = globalThis.__api;\n"
        + "(async () => {\n" + assertions + "\n})().catch(e => { console.error(e && e.message ? e.message : e); process.exit(1); });\n"
    )
    try:
        subprocess.run(
            [node, "-e", script], check=True, cwd=ROOT, capture_output=True, text=True
        )
    except subprocess.CalledProcessError as exc:
        raise AssertionError(exc.stderr or exc.output or "node harness failed")


def _policy(over):
    base = {
        "command_name": "give", "policy_kind": "delegable", "configurable": True,
        "allowed_modes": ["everyone", "administrators", "roles"], "locked_mode": None,
        "stored_policy": None, "required_discord_permissions": [], "permission_note": "",
        "caveats": [], "inherited_restrictions": [], "legacy_access_superseded": False,
        "has_legacy_role_allowlist": False, "sync_status": "unconfigured",
        "effective_access_unconditional": True, "effective_restriction_reasons": [],
        "default_member_permissions": None,
    }
    base.update(over)
    return base


def _render_setup(cmd, policy, list_over=None):
    list_obj = {
        "commands": [policy], "_roles": [], "_rolesReady": True,
        "guild_id": "222222222222222222", "step_up_oauth_available": True,
    }
    if list_over:
        list_obj.update(list_over)
    return (
        f"A._accessState.set({json.dumps(cmd)}, {json.dumps(policy)});\n"
        f"A.renderAccessPolicy({json.dumps(cmd)}, {json.dumps(list_obj)});\n"
    )


# ── Statistics / filter counting harness ────────────────────────────────────
# Exercises the real filterCommands()/updateStatsCounts() control flow against
# a minimal DOM so the counting model is verified behaviourally.
_STATS_BLOCK_START = "function filterCommands("
_STATS_BLOCK_END = "// Synchronize initial state:"

_STATS_HARNESS = r"""
class __StatsEl {
  constructor(id) { this.id = id; this.textContent = ''; this.hidden = false; this.value = ''; this.dataset = {}; this.style = {}; this.attributes = {}; this.classList = { toggle: () => {}, add: () => {}, remove: () => {} }; }
  setAttribute(k, v) { this.attributes[k] = v; }
  getAttribute(k) { return this.attributes[k]; }
  querySelectorAll() { return []; }
}
class __StatsCard {
  constructor(category, rows) { this.dataset = { category }; this._rows = rows; this.style = {}; }
  querySelectorAll(sel) { return sel === '.cmd-row' ? this._rows : []; }
}
class __StatsRow {
  constructor(ds) { this.dataset = ds; this.style = {}; }
}
const __els = {};
const __catalogRows = [];
const document = {
  getElementById: id => __els[id] || (__els[id] = new __StatsEl(id)),
  querySelectorAll: sel => {
    if (sel === '.cmd-category-card') return __cards;
    if (sel === '.cmd-row[data-catalog="1"]') return __catalogRows;
    return [];
  },
  createElement: () => new __StatsEl(''),
  addEventListener: () => {},
};
let _currentStatusFilter = 'all';
"""


def _run_stats_js(assertions, cards):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not available for UI helper behavior tests")
    start = TEMPLATE.index(_STATS_BLOCK_START)
    end = TEMPLATE.index(_STATS_BLOCK_END, start)
    block = TEMPLATE[start:end]
    card_js = ", ".join(
        "new __StatsCard(%s, [%s])" % (
            json.dumps(category),
            ", ".join("new __StatsRow(%s)" % json.dumps(ds) for ds in rows),
        )
        for category, rows in cards
    )
    script = (
        _STATS_HARNESS
        + "\n"
        + block
        + "\nconst __cards = ["
        + card_js
        + "];\n"
        + "__catalogRows.push(...__cards.flatMap(c => c._rows.filter(r => r.dataset.catalog === '1')));\n"
        + "globalThis.__stats = {filterCommands, updateStatsCounts, setStatusFilter, "
          "el: id => document.getElementById(id)};\n"
        + "const S = globalThis.__stats;\n"
        + "(async () => {\n"
        + assertions
        + "\n})().catch(e => { console.error(e && e.message ? e.message : e); process.exit(1); });\n"
    )
    try:
        subprocess.run(
            [node, "-e", script], check=True, cwd=ROOT, capture_output=True, text=True
        )
    except subprocess.CalledProcessError as exc:
        raise AssertionError(exc.stderr or exc.output or "node harness failed")


# ── Integration / structure ───────────────────────────────────────────────────

def test_manager_is_integrated_into_existing_command_editor_and_keeps_legacy_controls():
    assert 'section class="access-manager"' in TEMPLATE
    assert 'id="edit-cooldown-{{ cmd }}"' in TEMPLATE
    assert 'id="edit-enabled-roles-{{ cmd }}"' in TEMPLATE
    assert 'id="edit-disabled-channels-{{ cmd }}"' in TEMPLATE
    assert "saveCommandSettings('{{ cmd }}', this)" in TEMPLATE


def test_access_manager_uses_authoritative_api_and_fail_closed_classification():
    assert "fetch('/api/commands/groups'" in TEMPLATE
    assert "fetch(`/api/commands/access/${encodeURIComponent(cmd)}`" in TEMPLATE
    assert "p.configurable !== true" in TEMPLATE
    assert "p.allowed_modes.includes(requestedMode)" in TEMPLATE
    # Fail-closed rendering: locked/unclassified commands get an explicit
    # disabled state instead of an editable control. Classification labels are
    # supplied by the backend contract, never a second JS copy.
    assert "policyKindLabel(p.policy_kind)" in TEMPLATE
    assert "ACCESS_LOCKED_LABELS" not in TEMPLATE
    assert "policy_kind" in TEMPLATE
    assert "renderUnregisteredAccessState" in TEMPLATE
    # The classification codes themselves live in the backend contract.
    backend = _backend_error_messages()
    for code in ("command_excluded", "command_admin_locked", "command_unclassified"):
        assert code in backend


def test_access_writes_include_guild_context_and_role_selection_limits():
    assert "'X-Guild-ID': String(window.__GUILD_ID__ || '')" in TEMPLATE
    assert "role_ids.length < 1 || role_ids.length > 99" in TEMPLATE
    assert "String(r.id) === String(list.guild_id)" in TEMPLATE
    assert "r.assignable === false" in TEMPLATE
    assert "dataset.ready = list._rolesReady ? '1' : '0'" in TEMPLATE


def test_access_writes_handle_replace_oauth_confirmation_and_unconfirmed_failures():
    assert "confirm_replace_required" in TEMPLATE
    assert "confirm_replace:true" in TEMPLATE
    assert "oauth_step_up_required" in TEMPLATE
    assert "oauth_reauth_required" in TEMPLATE
    assert "Write outcome is unconfirmed" in TEMPLATE
    assert "await loadAccessPolicies();" in TEMPLATE


def test_category_d_caveat_messages_render_from_backend_objects_text_only():
    caveats = _category_d_caveats()
    commands = {"boostcolor", "ticket_close", "trade_history", "balance", "minigames_stats"}
    assert set(caveats) == commands
    messages = [item["message"] for command in sorted(commands) for item in caveats[command]]
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not available for UI helper behavior tests")
    helpers = "".join(
        _function_source(name, next_name)
        for name, next_name in [("accessCaveatMessages", "accessSaveOutcome")]
    )
    subprocess.run(
        [node, "-e", helpers + (
            "const actual = " + json.dumps(messages) + ";\n"
            "const rendered = accessCaveatMessages(actual.map(message => ({message})));\n"
            "if (JSON.stringify(rendered) !== JSON.stringify(actual)) throw Error('backend caveat messages were not preserved');\n"
            "if (rendered.some(message => message.includes('[object Object]'))) throw Error('object stringification');\n"
            "if (accessCaveatMessages(null).length || accessCaveatMessages({}).length) throw Error('malformed caveats should be ignored');\n"
            "if (accessCaveatMessages([{message: ''}, {message: 3}, null]).length) throw Error('invalid caveats should be ignored');\n"
        )],
        check=True, cwd=ROOT, capture_output=True, text=True,
    )
    assert "...accessCaveatMessages(p.caveats)" in TEMPLATE
    assert "innerHTML = p.caveats" not in TEMPLATE


def test_access_save_outcome_requires_authoritative_sync_confirmation():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not available for UI helper behavior tests")
    helpers = "".join(
        _function_source(name, next_name)
        for name, next_name in [
            ("syncStatusLabels", "accessModeLabel"),
            ("syncStatusLabel", "accessDefaultLabel"),
            ("accessSaveOutcome", "accessMessage"),
        ]
    )
    subprocess.run(
        [node, "-e", helpers + (
            "globalThis.window = {__SYNC_STATUS_LABELS__: {unconfigured: 'No policy saved', in_sync: 'Synced with Discord', discord_drift: 'Discord differs from saved policy', invalid_stored_policy: 'Saved policy invalid', command_re_registered: 'Command re-registered'}};\n"
            "const policy = status => ({commands:[{command_name:'demo',sync_status:status}]});\n"
            "const assert = (v,m) => { if (!v) throw Error(m); };\n"
            "assert(!accessSaveOutcome({ok:false},'demo').synchronized, 'failed refresh cannot claim sync');\n"
            "assert(accessSaveOutcome({ok:true,data:policy('in_sync')},'demo').synchronized, 'in_sync may confirm');\n"
            "assert(accessSaveOutcome({ok:true,data:policy('in_sync')},'demo',false).message === 'Synchronized with Discord.', 'manual refresh must not imply a save');\n"
            "const drift=accessSaveOutcome({ok:true,data:policy('discord_drift')},'demo');\n"
            "assert(!drift.synchronized && drift.message.includes('Discord differs from saved policy'), 'drift must stay visible as a label');\n"
            "assert(!drift.message.includes('discord_drift'), 'raw sync code must not reach the message');\n"
            "for (const [state, label] of [['invalid_stored_policy','Saved policy invalid'],['command_re_registered','Command re-registered'],['unconfigured','No policy saved']]) { const out=accessSaveOutcome({ok:true,data:policy(state)},'demo'); assert(!out.synchronized && out.message.includes(label), state+' must remain distinct'); }\n"
            "for (const data of [{commands:[{command_name:'demo'}]}, {}, null]) { const out=accessSaveOutcome({ok:true,data},'demo'); assert(!out.synchronized && (out.message.includes('unavailable') || out.message.includes('could not be verified')), 'missing metadata must not imply sync'); }\n"
            "assert(!accessSaveOutcome(null,'demo').synchronized, 'failed POST path cannot report sync');\n"
            "const stale=accessSaveOutcome({ok:false,stale:true},'demo');\n"
            "assert(!stale.synchronized && stale.message.indexOf('newer request') !== -1, 'stale refresh must not claim sync');\n"
        )],
        check=True, cwd=ROOT, capture_output=True, text=True,
    )
    assert "const refreshResult = await loadAccessPolicies();" in TEMPLATE
    assert "status.textContent = outcome.message;" in TEMPLATE
    assert "Saved and synchronized." not in TEMPLATE
    save_flow = _function_source("saveAccessPolicy", "fetchAccessRoles")
    assert "if (!response.ok || !data.success)" in save_flow
    # Failure text is emitted before any redraw and the pending selection is kept.
    assert "status.textContent = accessMessage(data.code, data)" in save_flow
    assert "restorePendingAccessSelection(cmd, requestedMode" in save_flow
    refresh_flow = _function_source("refreshAccessPolicy", "renderAccessPolicy")
    assert "loadAccessPolicies(true)" in refresh_flow
    assert "accessSaveOutcome(result, cmd, false)" in refresh_flow


def test_uncatalogued_command_filter_is_fail_closed_and_deduplicated():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not available for UI helper behavior tests")
    helpers = "".join(
        _function_source(name, next_name)
        for name, next_name in [("collectUncataloguedCommands", "renderUncataloguedCommands")]
    )
    subprocess.run(
        [node, "-e", helpers + (
            "const catalog=['balance'];\n"
            "const entries=[{command_name:'future_unknown',category:'U',policy_kind:'unclassified_locked',configurable:false,sync_status:'unconfigured'}, {command_name:'balance',category:'D',policy_kind:'delegable_with_caveats'}, {command_name:'backup_now',category:'A',policy_kind:'excluded'}, {command_name:'legacy_hidden',category:'X',policy_kind:'unsupported_type'}, {command_name:'future_unknown',category:'U',policy_kind:'unclassified_locked'}, {command_name:'</div><script>x</script>',category:'U'}, {category:'U'}, null, {command_name:'   '}];\n"
            "const rows=collectUncataloguedCommands(entries,catalog);\n"
            "if(rows.length!==2 || rows[0].name!=='future_unknown' || !rows[0].duplicate || rows[1].name!=='</div><script>x</script>') throw Error('uncatalogued command filtering failed');\n"
            "if(rows.some(x=>x.name==='backup_now'||x.name==='legacy_hidden'||x.name==='balance')) throw Error('hidden/catalog entries leaked');\n"
            "const hiddenWins=collectUncataloguedCommands([{command_name:'secret',category:'U'},{command_name:'secret',category:'A',policy_kind:'excluded'}],[]); if(hiddenWins.length) throw Error('A exclusion must win duplicates');\n"
        )],
        check=True, cwd=ROOT, capture_output=True, text=True,
    )
    renderer = _function_source("renderUncataloguedCommands", "accessCaveatMessages")
    assert "name.textContent = `/${entry.name}`" in renderer
    assert "No access-mode selector" not in renderer
    assert "access-save" not in renderer
    assert "'unclassified-command-section'" in renderer
    assert "data.orphaned_policies" not in renderer
    assert ".cmd-uncatalogued-row .cmd-row-name" in CSS
    assert "overflow-wrap: anywhere" in CSS
    base = (ROOT / "dashboard/templates/base.html").read_text()
    assert "v='20261205-1'" in base


# ── Shared error contract ─────────────────────────────────────────────────────

def test_frontend_error_contract_covers_every_backend_access_code():
    backend = _backend_error_messages()
    assert backend, "backend error contract must not be empty"
    # The template must render the backend-generated contract, not a hand-copied map.
    assert "window.__ACCESS_ERROR_MESSAGES__" in TEMPLATE
    assert "access_error_messages|default({}, true)|tojson" in TEMPLATE
    assert "messages[code] || (data && data.error)" in TEMPLATE
    # Every code the backend can return has a non-empty user-facing message.
    for code, message in backend.items():
        assert isinstance(code, str) and code
        assert isinstance(message, str) and message.strip(), code
    # Codes that are easy to omit are explicitly present.
    for code in ("app_level_conflict", "oauth_step_up_required", "command_access_conflict"):
        assert code in backend


def test_access_message_uses_backend_generated_contract():
    _run_access_js(
        "window.__ACCESS_ERROR_MESSAGES__ = {app_level_conflict: 'Conflict text'};\n"
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "assert(A.accessMessage('app_level_conflict', {}) === 'Conflict text', 'contract not used');\n"
        "assert(A.accessMessage('unknown_code', {error: 'fallback'}) === 'fallback', 'fallback broken');\n"
    )


# ── Behaviour: locked categories & defaults ───────────────────────────────────

def test_locked_categories_render_authoritative_state_not_empty():
    _run_access_js(
        _render_setup("addcoins", _policy({
            "command_name": "addcoins", "policy_kind": "admin_locked",
            "configurable": False, "allowed_modes": [], "locked_mode": "administrators",
            "required_discord_permissions": [{"flag": "administrator", "label": "Administrator", "bit": "8"}],
        }))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "const mode = A.el('access-mode-addcoins');\n"
        "const label = mode._options.find(o => o.value === mode.value);\n"
        "assert(label && label.textContent === 'Administrators only', 'admin-locked command must show Administrators only, got ' + (label && label.textContent));\n"
        "assert(mode.disabled === true, 'locked select must be disabled');\n"
        "assert(A.el('access-save-addcoins').disabled === true, 'locked save must be disabled');\n"
        "assert(A.el('access-status-addcoins').textContent.indexOf('Locked') !== -1, 'locked status missing');\n"
    )
    _run_access_js(
        _render_setup("backup_now", _policy({
            "command_name": "backup_now", "policy_kind": "excluded",
            "configurable": False, "allowed_modes": [], "locked_mode": None,
        }))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "const mode = A.el('access-mode-backup_now');\n"
        "const label = mode._options.find(o => o.value === mode.value);\n"
        "assert(label && label.textContent.length > 0, 'excluded command must not render an empty dropdown');\n"
        "assert(mode.value !== '', 'excluded command select must have a value');\n"
        "assert(mode.disabled === true && A.el('access-save-backup_now').disabled === true, 'excluded controls must be disabled');\n"
    )


def test_missing_policy_does_not_display_everyone_for_admin_default():
    _run_access_js(
        _render_setup("kick", _policy({
            "command_name": "kick", "policy_kind": "delegable_with_permissions",
            "default_member_permissions": "0",
            "required_discord_permissions": [{"flag": "kick_members", "label": "Kick Members", "bit": "2"}],
        }))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "const mode = A.el('access-mode-kick');\n"
        "const label = mode._options.find(o => o.value === mode.value);\n"
        "assert(mode.value === A.ACCESS_MODE_DEFAULT_VALUE, 'must select the explicit placeholder, got ' + mode.value);\n"
        "assert(label && label.textContent.indexOf('No custom policy') !== -1, 'placeholder label missing');\n"
        "assert(label.textContent !== 'Everyone', 'must not present Everyone as the effective policy');\n"
        "assert(A.el('access-details-kick').textContent.indexOf('Administrator only') !== -1, 'details must explain the admin-only default');\n"
    )
    _run_access_js(
        _render_setup("give", _policy({"command_name": "give", "default_member_permissions": None}))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "assert(A.el('access-details-give').textContent.indexOf('Discord default: Everyone') !== -1, 'public default must be explained');\n"
    )


def test_saved_policy_is_shown_and_placeholder_is_not_saved():
    _run_access_js(
        _render_setup("give", _policy({
            "command_name": "give",
            "stored_policy": {"access_mode": "administrators", "role_ids": []},
            "sync_status": "in_sync",
        }))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "const mode = A.el('access-mode-give');\n"
        "assert(mode.value === 'administrators', 'saved mode must be selected, got ' + mode.value);\n"
        "assert(A.el('access-summary-give').textContent.indexOf('saved: Administrators only') !== -1, 'summary must show saved state');\n"
    )
    # Selecting the placeholder must never POST or claim a save.
    _run_access_js(
        _render_setup("give", _policy({"command_name": "give"}))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "A.saveAccessPolicy('give', A.el('access-save-give'));\n"
        "assert(A.state.posts.length === 0, 'placeholder save must not POST');\n"
        "assert(A.el('access-status-give').textContent.indexOf('Choose a visibility setting') !== -1, 'placeholder save must be refused with guidance');\n"
    )


# ── Behaviour: unregistered catalog entries ───────────────────────────────────

def test_unregistered_catalog_entry_is_not_stuck_loading():
    _run_access_js(
        "A._accessState.delete('daily');\n"
        "A.renderAccessPolicy('daily', {commands: [], _roles: [], _rolesReady: true, guild_id: '222222222222222222', step_up_oauth_available: true});\n"
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "const summary = A.el('access-summary-daily').textContent;\n"
        "assert(summary.indexOf('Not a Discord slash command') !== -1, 'clear unregistered state missing: ' + summary);\n"
        "assert(summary.indexOf('Loading') === -1, 'must not remain in loading state');\n"
        "assert(A.el('access-mode-daily').disabled === true, 'unregistered select must be disabled');\n"
        "assert(A.el('access-save-daily').disabled === true, 'unregistered save must be disabled');\n"
        "assert(A.el('access-details-daily').textContent.indexOf('does not apply') !== -1, 'explanation missing');\n"
    )


# ── Behaviour: Step-up authorization ──────────────────────────────────────────

def test_step_up_requirement_is_surfaced_before_saving():
    _run_access_js(
        _render_setup("give", _policy({"command_name": "give"}),
                      {"step_up_oauth_available": False, "step_up_oauth_status": "insufficient_scope",
                       "step_up_oauth_url": "/auth/discord/command-permissions"})
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "const note = A.el('access-stepup-give');\n"
        "assert(note.hidden === false, 'step-up notice must be visible');\n"
        "assert(note.textContent.indexOf('needs one more Discord authorization') !== -1, 'explanation missing');\n"
        "assert(note._options.some(o => o.textContent === 'Authorize Discord command permissions'), 'authorize action missing');\n"
    )
    _run_access_js(
        _render_setup("give", _policy({"command_name": "give"}), {"step_up_oauth_available": True})
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "assert(A.el('access-stepup-give').hidden === true, 'step-up notice must hide when authorized');\n"
    )


# ── Behaviour: save outcomes ──────────────────────────────────────────────────

def test_failed_save_preserves_selection_and_reports_error():
    _run_access_js(
        _render_setup("give", _policy({"command_name": "give"}))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "A.el('access-mode-give').value = 'administrators';\n"
        "A.state.postMode = 'stepup';\n"
        "A.state.posts = [];\n"
        "await A.saveAccessPolicy('give', A.el('access-save-give'));\n"
        "const mode = A.el('access-mode-give'), status = A.el('access-status-give');\n"
        "assert(mode.value === 'administrators', 'failed save must keep the attempted selection, got ' + mode.value);\n"
        "assert(status.textContent.indexOf('Additional Discord authorization is required') !== -1, 'failure message missing: ' + status.textContent);\n"
        "assert(A.state.posts.length === 1 && A.state.posts[0].mode === 'administrators', 'POST body wrong');\n"
        "assert(status.textContent.indexOf('Unsaved selection kept') !== -1, 'must distinguish unsaved selection');\n"
    )
def test_successful_save_shows_authoritative_saved_state():
    _run_access_js(
        _render_setup("give", _policy({"command_name": "give"}))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "A.state.postMode = 'success';\n"
        "A.state.getResponse = {success: true, guild_id: '222222222222222222', step_up_oauth_available: true,\n"
        "  commands: [" + json.dumps(_policy({
            "command_name": "give",
            "stored_policy": {"access_mode": "administrators", "role_ids": []},
            "sync_status": "in_sync",
        })) + "]};\n"
        "A.el('access-mode-give').value = 'administrators';\n"
        "await A.saveAccessPolicy('give', A.el('access-save-give'));\n"
        "assert(A.el('access-mode-give').value === 'administrators', 'authoritative saved mode must be shown');\n"
        "assert(A.el('access-status-give').textContent.indexOf('saved and synchronized') !== -1, 'authoritative confirmation missing: ' + A.el('access-status-give').textContent);\n"
    )


def test_conflict_save_keeps_pending_selection_and_distinguishes_saved():
    _run_access_js(
        _render_setup("give", _policy({
            "command_name": "give",
            "stored_policy": {"access_mode": "everyone", "role_ids": []},
            "sync_status": "in_sync",
        }))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "A.state.postMode = 'conflict';\n"
        "A.state.getResponse = {success: true, guild_id: '222222222222222222', step_up_oauth_available: true,\n"
        "  commands: [" + json.dumps(_policy({
            "command_name": "give",
            "stored_policy": {"access_mode": "everyone", "role_ids": []},
            "sync_status": "in_sync",
        })) + "]};\n"
        "A.el('access-mode-give').value = 'administrators';\n"
        "await A.saveAccessPolicy('give', A.el('access-save-give'));\n"
        "const status = A.el('access-status-give').textContent;\n"
        "assert(A.el('access-mode-give').value === 'administrators', 'pending selection must be restored after refresh, got ' + A.el('access-mode-give').value);\n"
        "assert(status.indexOf('Unsaved selection kept') !== -1, 'unsaved marker missing: ' + status);\n"
        "assert(status.indexOf('saved: Everyone') !== -1, 'saved value must be distinguished: ' + status);\n"
    )


def test_legacy_role_picker_is_disabled_when_access_policy_manages_command():
    loader = _function_source("loadCommandSettings", "saveCommandSettings") or _function_source(
        "loadCommandSettings", "async function saveCommandSettings"
    )
    assert "data.access_policy_managed === true" in loader
    assert "edit-enabled-roles-${cmd}" in loader
    assert "legacy-allow-roles-hint-${cmd}" in loader
    # The managed hint exists in the markup and is hidden by default.
    assert 'id="legacy-allow-roles-hint-{{ cmd }}"' in TEMPLATE
    assert "access_policy_managed" in (ROOT / "dashboard/app.py").read_text()


# ── Behaviour: Command Visibility naming, defaults, Restricted integration ────

def test_command_visibility_naming_and_explanation_are_present():
    assert "Command Visibility" in TEMPLATE
    assert "Control who can see and use this command in Discord." in TEMPLATE
    # The three modes keep their names; "Selected roles" is the user-facing label.
    assert "Selected roles" in TEMPLATE
    assert "Everyone" in TEMPLATE and "Administrators only" in TEMPLATE
    # No second visibility system / hide-show toggle was introduced.
    assert "toggleVisibility" not in TEMPLATE
    assert 'id="edit-visible-' not in TEMPLATE
    assert 'name="visible"' not in TEMPLATE
    # Legacy settings survive untouched alongside the new control.
    assert 'id="edit-enabled-roles-{{ cmd }}"' in TEMPLATE
    assert 'id="edit-disabled-channels-{{ cmd }}"' in TEMPLATE
    # The visibility save action is distinct from the legacy Save Changes action.
    assert ">Save visibility</button>" in TEMPLATE
    assert "saveCommandSettings('{{ cmd }}', this)" in TEMPLATE


def test_discord_native_permission_relationship_is_explained():
    assert "Discord's own command permissions" in TEMPLATE
    assert "administrator override" in TEMPLATE
    assert "does not unregister or delete the command" in TEMPLATE


def test_mode_labels_are_user_facing_and_match_the_three_modes():
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "assert(A.accessModeLabel('everyone') === 'Everyone', 'everyone label');\n"
        "assert(A.accessModeLabel('administrators') === 'Administrators only', 'admin label');\n"
        "assert(A.accessModeLabel('roles') === 'Selected roles', 'roles label');\n"
    )


def test_saved_policy_always_surfaces_the_discord_default():
    # No custom policy: default is shown as-is.
    _run_access_js(
        _render_setup("kick", _policy({
            "command_name": "kick", "default_member_permissions": "0",
        }))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "const text = A.el('access-details-kick').textContent;\n"
        "assert(text.indexOf('No custom policy') !== -1, 'missing no-custom state: ' + text);\n"
        "assert(text.indexOf('Discord default: Administrator only') !== -1, 'default hidden: ' + text);\n"
    )
    # A saved Everyone policy overrides the default but must not hide it.
    _run_access_js(
        _render_setup("kick", _policy({
            "command_name": "kick", "default_member_permissions": "0",
            "stored_policy": {"access_mode": "everyone", "role_ids": []},
            "sync_status": "in_sync",
        }))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "const text = A.el('access-details-kick').textContent;\n"
        "assert(text.indexOf('Saved configuration: Everyone') !== -1, 'saved state missing: ' + text);\n"
        "assert(text.indexOf('Discord default: Administrator only (overridden by the saved policy)') !== -1,\n"
        "        'default must stay visible when overridden: ' + text);\n"
    )


def test_restricted_reasons_render_from_backend_labels():
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "window.__RESTRICTION_REASON_LABELS__ = {policy_administrators: 'Administrators only',"
        " policy_roles: 'Selected roles', discord_default: 'Discord default',"
        " legacy_rules: 'Legacy role/channel rules', locked_permanent: 'Permanently locked',"
        " locked_administrators: 'Administrators only'};\n"
        "assert(A.restrictionLabel(['policy_administrators']) === 'Administrators only', 'single reason');\n"
        "assert(A.restrictionLabel(['policy_roles', 'legacy_rules']) === 'Selected roles · Legacy role/channel rules', 'joined: ' + A.restrictionLabel(['policy_roles','legacy_rules']));\n"
        "assert(A.restrictionLabel([]) === 'Restricted', 'empty fallback');\n"
        "assert(A.restrictionLabel(['unknown_code']) === 'Restricted', 'unknown codes ignored');\n"
        "assert(A.restrictionLabel('legacy_rules') === 'Restricted', 'non-array ignored');\n"
    )


def test_set_row_restriction_updates_dataset_and_chip_text():
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "window.__RESTRICTION_REASON_LABELS__ = {policy_administrators: 'Administrators only',"
        " legacy_rules: 'Legacy role/channel rules'};\n"
        "const row = {dataset: {command: 'give', restrictionReasons: '', legacyRestricted: '0'}};\n"
        "A.setRowRestriction(row, ['policy_administrators']);\n"
        "assert(row.dataset.restricted === '1', 'must be restricted');\n"
        "assert(row.dataset.restrictionReasons === 'policy_administrators', 'reasons not stored');\n"
        "const chip = A.el('chip-restricted-give');\n"
        "assert(chip.getAttribute('aria-label') === 'Restricted — Administrators only', 'aria label: ' + chip.getAttribute('aria-label'));\n"
        "assert(chip.getAttribute('title') === 'Restricted — Administrators only', 'title missing');\n"
        "A.setRowRestriction(row, []);\n"
        "assert(row.dataset.restricted === '0' && row.dataset.restrictionReasons === '', 'must clear');\n"
        "assert(chip.getAttribute('aria-label') === 'Not restricted', 'cleared aria label');\n"
    )


def test_apply_effective_restriction_uses_authoritative_payload_only():
    """The API payload is the single source of truth for row restrictions.

    A superseded legacy allowlist arrives as ``data-legacy-restricted`` from the
    server but must not be re-injected once the authoritative payload says the
    command is not legacy-restricted; active legacy rules are already part of
    the payload's reasons.
    """
    active = _policy({
        "command_name": "give",
        "effective_restriction": {
            "restricted": True,
            "reasons": ["policy_administrators", "legacy_rules"],
        },
    })
    superseded = _policy({
        "command_name": "kick",
        "effective_restriction": {"restricted": True, "reasons": ["policy_administrators"]},
    })
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "window.__RESTRICTION_REASON_LABELS__ = {policy_administrators: 'Administrators only', legacy_rules: 'Legacy role/channel rules'};\n"
        "A._accessState.set('give', " + json.dumps(active) + ");\n"
        "A._accessState.set('kick', " + json.dumps(superseded) + ");\n"
        "const activeRow = {dataset: {command: 'give', restrictionReasons: 'locked_permanent', legacyRestricted: '1'}};\n"
        "const supersededRow = {dataset: {command: 'kick', restrictionReasons: '', legacyRestricted: '1'}};\n"
        "document.querySelectorAll = sel => (sel === '.cmd-row[data-command]' ? [activeRow, supersededRow] : []);\n"
        "A.applyEffectiveRestrictions();\n"
        "assert(activeRow.dataset.restrictionReasons === 'policy_administrators,legacy_rules',\n"
        "       'active legacy must come from the payload: ' + activeRow.dataset.restrictionReasons);\n"
        "assert(supersededRow.dataset.restrictionReasons === 'policy_administrators',\n"
        "       'superseded allowlist must not be re-injected: ' + supersededRow.dataset.restrictionReasons);\n"
    )


def test_stale_access_response_cannot_overwrite_newer_state():
    # A slower first request must be discarded when a newer one has started.
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "A.state.getResponse = {success: true, guild_id: '222222222222222222',"
        " step_up_oauth_available: true, commands: []};\n"
        "const first = A.loadAccessPolicies();\n"
        "const second = A.loadAccessPolicies(true);\n"
        "const [r1, r2] = await Promise.all([first, second]);\n"
        "assert(r1.stale === true, 'older request must be marked stale');\n"
        "assert(r2.ok === true, 'newest request must win');\n"
    )


def test_app_level_conflict_message_uses_backend_ids_and_known_role_names():
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "A.setRoles({'800000000000000010': 'Admin'});\n"
        "const detail = A.accessAppLevelConflictDetail({conflicting_role_ids: ['800000000000000010'], conflicting_user_ids: ['1234567890']});\n"
        "assert(detail.indexOf('Admin') !== -1, 'known role name must be resolved');\n"
        "assert(detail.indexOf('1234567890') !== -1, 'unknown target id must be preserved');\n"
        "assert(detail.indexOf('Integrations') !== -1, 'must point at Server Settings → Integrations');\n"
        "const fallback = A.accessAppLevelConflictDetail({conflicting_role_ids: ['999']});\n"
        "assert(fallback.indexOf('999') !== -1, 'unresolved role id must be shown, not fabricated');\n"
    )


def test_effective_restriction_details_use_friendly_labels():
    """Details explain effective Discord reasons; raw engine codes never leak."""
    policy = _policy({
        "command_name": "kick",
        "effective_access_unconditional": False,
        "effective_restriction_reasons": [
            "required_discord_permissions",
            "default_member_permissions_restricted",
        ],
    })
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "window.__EFFECTIVE_RESTRICTION_REASON_LABELS__ = {"
        "required_discord_permissions: 'Required Discord permissions', "
        "default_member_permissions_restricted: 'Restricted by Discord\u2019s default permissions'};\n"
        + _render_setup("kick", policy)
        + "const text = A.el('access-details-kick').textContent;\n"
        "assert(text.indexOf('Required Discord permissions') !== -1, 'friendly label missing: ' + text);\n"
        "assert(text.indexOf('Restricted by Discord\u2019s default permissions') !== -1, 'default label missing: ' + text);\n"
        "assert(text.indexOf('required_discord_permissions') === -1, 'raw code leaked: ' + text);\n"
        "assert(text.indexOf('default_member_permissions_restricted') === -1, 'raw code leaked: ' + text);\n"
    )


def test_drift_presentation_separates_saved_configuration_from_live_discord_state():
    """Both drift directions stay distinguishable; the ambiguous label is gone.

    Direction 1: the saved configuration allows everyone, but Discord currently
    denies @everyone. Direction 2: the saved configuration restricts to
    administrators, but Discord currently allows everyone. The details must say
    which state each phrase describes instead of labelling one "effective".
    """
    live_denies = _policy({
        "command_name": "give",
        "stored_policy": {"access_mode": "everyone", "role_ids": []},
        "sync_status": "discord_drift",
        "effective_access_unconditional": False,
        "effective_restriction_reasons": ["command_everyone_denied"],
        "effective_restriction": {"restricted": False, "reasons": []},
    })
    live_allows = _policy({
        "command_name": "kick",
        "stored_policy": {"access_mode": "administrators", "role_ids": []},
        "sync_status": "discord_drift",
        "effective_access_unconditional": True,
        "effective_restriction_reasons": [],
        "effective_restriction": {"restricted": True, "reasons": ["policy_administrators"]},
    })
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "window.__EFFECTIVE_RESTRICTION_REASON_LABELS__ = "
        "{command_everyone_denied: '@everyone is denied in Discord'};\n"
        "window.__SYNC_STATUS_LABELS__ = {discord_drift: 'Discord differs from saved policy'};\n"
        + _render_setup("give", live_denies)
        + _render_setup("kick", live_allows)
        + "const giveDetails = A.el('access-details-give').textContent;\n"
        "const giveSummary = A.el('access-summary-give').textContent;\n"
        "const kickDetails = A.el('access-details-kick').textContent;\n"
        "assert(giveDetails.indexOf('Saved configuration: Everyone') !== -1, 'saved config: ' + giveDetails);\n"
        "assert(giveDetails.indexOf('Discord currently: @everyone is denied in Discord') !== -1, 'live deny: ' + giveDetails);\n"
        "assert(giveDetails.indexOf('Effective restrictions') === -1, 'ambiguous label must be gone: ' + giveDetails);\n"
        "assert(giveSummary.indexOf('Discord differs from saved policy') !== -1, 'sync state: ' + giveSummary);\n"
        "assert(kickDetails.indexOf('Saved configuration: Administrators only') !== -1, 'saved config: ' + kickDetails);\n"
        "assert(kickDetails.indexOf('Discord currently: allows everyone') !== -1, 'live allow: ' + kickDetails);\n"
        "assert(kickDetails.indexOf('Effective restrictions') === -1, 'ambiguous label must be gone: ' + kickDetails);\n"
    )


def test_drift_does_not_change_chip_or_statistic_source():
    """Chips/statistics/filters stay configuration-based during drift.

    A live Discord denial must not restrict a command whose saved configuration
    allows everyone, and a live Discord allow must not unrestrict a command whose
    saved configuration restricts it.
    """
    config_allows_live_denies = _policy({
        "command_name": "give",
        "stored_policy": {"access_mode": "everyone", "role_ids": []},
        "sync_status": "discord_drift",
        "effective_access_unconditional": False,
        "effective_restriction_reasons": ["command_everyone_denied"],
        "effective_restriction": {"restricted": False, "reasons": []},
    })
    config_restricts_live_allows = _policy({
        "command_name": "kick",
        "stored_policy": {"access_mode": "administrators", "role_ids": []},
        "sync_status": "discord_drift",
        "effective_access_unconditional": True,
        "effective_restriction_reasons": [],
        "effective_restriction": {"restricted": True, "reasons": ["policy_administrators"]},
    })
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "window.__RESTRICTION_REASON_LABELS__ = {policy_administrators: 'Administrators only'};\n"
        "window.__EFFECTIVE_RESTRICTION_REASON_LABELS__ = "
        "{command_everyone_denied: '@everyone is denied in Discord'};\n"
        "A._accessState.set('give', " + json.dumps(config_allows_live_denies) + ");\n"
        "A._accessState.set('kick', " + json.dumps(config_restricts_live_allows) + ");\n"
        "const giveRow = {dataset: {command: 'give', restrictionReasons: ''}};\n"
        "const kickRow = {dataset: {command: 'kick', restrictionReasons: ''}};\n"
        "document.querySelectorAll = sel => (sel === '.cmd-row[data-command]' ? [giveRow, kickRow] : []);\n"
        "A.applyEffectiveRestrictions();\n"
        "assert(giveRow.dataset.restricted === '0' && giveRow.dataset.restrictionReasons === '',\n"
        "       'live Discord denial must not restrict the config-based chip: ' + giveRow.dataset.restrictionReasons);\n"
        "assert(kickRow.dataset.restricted === '1' && kickRow.dataset.restrictionReasons === 'policy_administrators',\n"
        "       'saved configuration must still restrict the chip: ' + kickRow.dataset.restrictionReasons);\n"
    )


def test_refresh_row_chips_keeps_owner_only_restriction():
    """A legacy settings save must not drop the owner-only Restricted reason."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not available for UI helper behavior tests")
    chips = _function_source("refreshRowChips", "openCategoryRestrictModal")
    script = (
        "const _accessState = new Map(); let _accessRolesById = {};\n"
        + _access_js_block()
        + chips
        + _HARNESS
        + "\n"
        + "globalThis.__api = {refreshRowChips, setRowRestriction, _accessState};\n"
        + "const A = globalThis.__api;\n"
        + "(async () => {\n"
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        + "window.__RESTRICTION_REASON_LABELS__ = {policy_roles: 'Selected roles',"
        " legacy_owner_only: 'Server owner only'};\n"
        + "A._accessState.set('give', {effective_restriction: {restricted: true,"
        " reasons: ['policy_roles']}});\n"
        + "const row = {dataset: {command: 'give', restrictionReasons: 'policy_roles',"
        " legacyRestricted: '0'}};\n"
        + "document.getElementById = id => (id === 'cmd-give' ? row : null);\n"
        + "A.refreshRowChips('give', {owner_only: true, disabled_roles: [],"
        " enabled_channels: [], disabled_channels: [], enabled_roles: []});\n"
        + "assert(row.dataset.restrictionReasons === 'policy_roles,legacy_owner_only',"
        "       'owner-only reason must be retained: ' + row.dataset.restrictionReasons);\n"
        + "assert(row.dataset.restricted === '1', 'row stays restricted');\n"
        + "A.refreshRowChips('give', {owner_only: false, disabled_roles: [],"
        " enabled_channels: [], disabled_channels: [], enabled_roles: []});\n"
        + "assert(row.dataset.restrictionReasons === 'policy_roles',"
        "       'owner-only reason must clear with the authoritative toggle: ' + row.dataset.restrictionReasons);\n"
        + "\n})().catch(e => { console.error(e && e.message ? e.message : e); process.exit(1); });\n"
    )
    try:
        subprocess.run(
            [node, "-e", script], check=True, cwd=ROOT, capture_output=True, text=True
        )
    except subprocess.CalledProcessError as exc:
        raise AssertionError(exc.stderr or exc.output or "node harness failed")


def test_policy_and_sync_labels_render_without_raw_codes():
    """Classification/sync values are explained, never shown as raw codes."""
    policy = _policy({
        "command_name": "give",
        "policy_kind": "delegable_with_caveats",
        "sync_status": "discord_drift",
        "inherited_restrictions": [
            {"id": "800000000000000010", "type": 1, "permission": False, "kind": "role_denied"},
            {"id": "222222222222222222", "type": 1, "permission": False, "kind": "everyone_denied"},
            {"id": "1001", "type": 3, "permission": False, "kind": "channel_denied"},
        ],
    })
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "window.__POLICY_KIND_LABELS__ = {delegable_with_caveats: 'Configurable — see notes',"
        " admin_locked: 'Administrators only', excluded: 'Permanently locked'};\n"
        "window.__SYNC_STATUS_LABELS__ = {discord_drift: 'Discord differs from saved policy',"
        " in_sync: 'Synced with Discord', unconfigured: 'No policy saved'};\n"
        "window.__INHERITED_RESTRICTION_LABELS__ = {role_denied: 'a Discord role is denied',"
        " everyone_denied: '@everyone is denied by the application default',"
        " channel_denied: 'a Discord channel is denied'};\n"
        "A.setRoles({'800000000000000010': 'Admins'});\n"
        + _render_setup("give", policy)
        + "const summary = A.el('access-summary-give').textContent;\n"
        "const details = A.el('access-details-give').textContent;\n"
        "assert(summary.indexOf('classification: Configurable — see notes') !== -1, 'kind label: ' + summary);\n"
        "assert(summary.indexOf('sync: Discord differs from saved policy') !== -1, 'sync label: ' + summary);\n"
        "assert(summary.indexOf('delegable_with_caveats') === -1, 'raw policy_kind leaked: ' + summary);\n"
        "assert(summary.indexOf('discord_drift') === -1, 'raw sync_status leaked: ' + summary);\n"
        "assert(details.indexOf('role \"Admins\" denied') !== -1, 'role name not resolved: ' + details);\n"
        "assert(details.indexOf('@everyone is denied') !== -1, 'everyone label missing: ' + details);\n"
        "assert(details.indexOf('a Discord channel is denied') !== -1, 'channel label missing: ' + details);\n"
        "assert(details.indexOf('JSON.stringify') === -1, 'raw JSON rendering detected');\n"
        "assert(details.indexOf('\"kind\"') === -1, 'raw diagnostic object leaked: ' + details);\n"
    )


def test_locked_category_status_uses_friendly_label():
    _run_access_js(
        _render_setup("backup_now", _policy({
            "command_name": "backup_now", "policy_kind": "excluded",
            "configurable": False, "allowed_modes": [], "locked_mode": None,
        }))
        + "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "window.__POLICY_KIND_LABELS__ = {excluded: 'Permanently locked'};\n"
        "A.renderAccessPolicy('backup_now', {commands: [A._accessState.get('backup_now')], _roles: [],"
        " _rolesReady: true, guild_id: '222222222222222222', step_up_oauth_available: true});\n"
        "assert(A.el('access-status-backup_now').textContent.indexOf('Locked: Permanently locked') !== -1,\n"
        "       'locked status label: ' + A.el('access-status-backup_now').textContent);\n"
    )


def test_access_load_failure_is_actionable_and_never_settled():
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "A.state.getMode = 'http';\n"
        "const result = await A.loadAccessPolicies();\n"
        "assert(result.ok === false, 'request must fail');\n"
        "const mode = A.el('access-mode-give');\n"
        "assert(mode.disabled === true, 'selector must stay disabled while unverified');\n"
        "assert(mode.value === '__unverified__', 'must not fall back to Everyone: ' + mode.value);\n"
        "assert(mode.getAttribute('data-unverified') === '1', 'must be marked unverified');\n"
        "const summary = A.el('access-summary-give').textContent;\n"
        "assert(summary.indexOf('could not be retrieved') !== -1, 'summary must explain: ' + summary);\n"
        "assert(summary.indexOf('Loading') === -1, 'must not remain loading: ' + summary);\n"
        "const status = A.el('access-status-give').textContent;\n"
        "assert(status.indexOf('Refresh visibility status') !== -1, 'retry must be named: ' + status);\n"
        "const banner = A.el('access-load-status');\n"
        "assert(banner.hidden === false, 'page banner must be visible');\n"
        "assert(banner.textContent.indexOf('could not be retrieved') !== -1, 'banner must explain: ' + banner.textContent);\n"
    )


def test_access_load_failure_keeps_unregistered_state_settled():
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "document.querySelectorAll = sel => (sel === '[data-access-command]' ? [{dataset: {accessCommand: 'daily', accessUnregistered: '1'}}] : []);\n"
        "A.state.getMode = 'http';\n"
        "const result = await A.loadAccessPolicies();\n"
        "assert(result.ok === false, 'request must fail');\n"
        "assert(A.el('access-summary-daily').textContent === 'Not a Discord slash command', "
        "'unregistered state must be preserved: ' + A.el('access-summary-daily').textContent);\n"
        "assert(A.el('access-mode-daily').value === '__unregistered__', "
        "'unregistered selector must stay: ' + A.el('access-mode-daily').value);\n"
    )


def test_access_malformed_payload_is_fail_closed():
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "A.state.getMode = 'malformed';\n"
        "const result = await A.loadAccessPolicies();\n"
        "assert(result.ok === false, 'malformed payload must fail');\n"
        "assert(A.el('access-mode-give').value === '__unverified__', 'malformed payload must not look settled');\n"
    )


def test_access_retry_recovers_after_failure():
    policy = _policy({})
    _run_access_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "A.state.getMode = 'http';\n"
        "const failed = await A.loadAccessPolicies();\n"
        "assert(failed.ok === false, 'first load fails');\n"
        "A.state.getMode = 'ok';\n"
        "A.state.getResponse = {success: true, guild_id: '222222222222222222',"
        " step_up_oauth_available: true, commands: [" + json.dumps(policy) + "]};\n"
        "await A.refreshAccessPolicy('give');\n"
        "const mode = A.el('access-mode-give');\n"
        "assert(mode.disabled === false, 'retry must re-enable the selector');\n"
        "assert(mode.getAttribute('data-unverified') === undefined, 'unverified marker must clear');\n"
        "assert(A.el('access-load-status').hidden === true, 'banner must clear after recovery');\n"
        "assert(A.el('access-summary-give').textContent.indexOf('no custom policy') !== -1, 'authoritative state must render');\n"
    )


def test_stats_and_filter_counts_share_one_registered_row_model():
    cards = [
        ("Moderation", [
            {"command": "kick", "search": "kick", "enabled": "1", "restricted": "1", "catalog": "1", "discordCommand": "1"},
            {"command": "ban", "search": "ban", "enabled": "1", "restricted": "0", "catalog": "1", "discordCommand": "1"},
        ]),
        ("Other", [
            {"command": "afk", "search": "afk", "enabled": "1", "restricted": "1", "catalog": "1", "discordCommand": "0"},
            {"command": "daily", "search": "daily", "enabled": "0", "restricted": "0", "catalog": "1", "discordCommand": "0"},
        ]),
        ("Uncatalogued", [
            {"command": "future", "search": "future", "enabled": "0", "restricted": "1", "catalog": "0", "discordCommand": "0"},
        ]),
    ]
    _run_stats_js(
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "S.updateStatsCounts();\n"
        "assert(S.el('stat-total-count').textContent === 4, 'total must count catalog rows only: ' + S.el('stat-total-count').textContent);\n"
        "assert(S.el('stat-restricted-count').textContent === 1, 'restricted must count registered slash rows only: ' + S.el('stat-restricted-count').textContent);\n"
        "assert(S.el('stat-enabled-count').textContent === 3, 'enabled must count catalog rows: ' + S.el('stat-enabled-count').textContent);\n"
        "assert(S.el('stat-disabled-count').textContent === 1, 'disabled must count catalog rows: ' + S.el('stat-disabled-count').textContent);\n"
        "S.setStatusFilter('restricted');\n"
        "assert(S.el('cmd-active-filter-summary').textContent === 'Showing 1 matching commands', 'restricted filter must match the statistic: ' + S.el('cmd-active-filter-summary').textContent);\n"
        "S.setStatusFilter('all');\n"
        "assert(S.el('cmd-active-filter-summary').style.display === 'none', 'summary hidden for the default view');\n"
        "S.el('cmd-search-input').value = 'kick';\n"
        "S.filterCommands();\n"
        "assert(S.el('cmd-active-filter-summary').textContent === 'Showing 1 matching commands', 'search must count catalog rows: ' + S.el('cmd-active-filter-summary').textContent);\n",
        cards,
    )
