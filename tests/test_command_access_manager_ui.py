from pathlib import Path
import ast
import json
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / "dashboard/templates/manage/commands.html").read_text()
BACKEND = (ROOT / "dashboard/utils/discord_command_permissions.py").read_text()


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


def _run_js(assertions, helper_pairs):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not available for UI helper behavior tests")
    helpers = "".join(_function_source(name, next_name) for name, next_name in helper_pairs)
    subprocess.run([node, "-e", helpers + assertions], check=True, cwd=ROOT, capture_output=True, text=True)


def test_manager_is_integrated_into_existing_command_editor_and_keeps_legacy_controls():
    assert 'section class="access-manager"' in TEMPLATE
    assert 'id="edit-cooldown-{{ cmd }}"' in TEMPLATE
    assert 'id="edit-enabled-roles-{{ cmd }}"' in TEMPLATE
    assert 'id="edit-disabled-channels-{{ cmd }}"' in TEMPLATE
    assert "saveCommandSettings('{{ cmd }}', this)" in TEMPLATE


def test_access_manager_uses_authoritative_api_and_fail_closed_classification():
    assert "fetch('/api/commands/access'" in TEMPLATE
    assert "fetch(`/api/commands/access/${encodeURIComponent(cmd)}`" in TEMPLATE
    assert "p.configurable !== true" in TEMPLATE
    assert "!p.allowed_modes?.includes(mode?.value)" in TEMPLATE
    assert "command_unclassified" in TEMPLATE
    assert "command_admin_locked" in TEMPLATE
    assert "command_excluded" in TEMPLATE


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
    _run_js(
        "const actual = " + json.dumps(messages) + ";\n"
        "const rendered = accessCaveatMessages(actual.map(message => ({message})));\n"
        "if (JSON.stringify(rendered) !== JSON.stringify(actual)) throw Error('backend caveat messages were not preserved');\n"
        "if (rendered.some(message => message.includes('[object Object]'))) throw Error('object stringification');\n"
        "if (accessCaveatMessages(null).length || accessCaveatMessages({}).length) throw Error('malformed caveats should be ignored');\n"
        "if (accessCaveatMessages([{message: ''}, {message: 3}, null]).length) throw Error('invalid caveats should be ignored');\n",
        [("accessCaveatMessages", "accessSaveOutcome")],
    )
    assert "...accessCaveatMessages(p.caveats)" in TEMPLATE
    assert "innerHTML = p.caveats" not in TEMPLATE


def test_access_save_outcome_requires_authoritative_sync_confirmation():
    _run_js(
        "const policy = status => ({commands:[{command_name:'demo',sync_status:status}]});\n"
        "const assert = (v,m) => { if (!v) throw Error(m); };\n"
        "assert(!accessSaveOutcome({ok:false},'demo').synchronized, 'failed refresh cannot claim sync');\n"
        "assert(accessSaveOutcome({ok:true,data:policy('in_sync')},'demo').synchronized, 'in_sync may confirm');\n"
        "assert(accessSaveOutcome({ok:true,data:policy('in_sync')},'demo',false).message === 'Synchronization state: in_sync.', 'manual refresh must not imply a save');\n"
        "const drift=accessSaveOutcome({ok:true,data:policy('discord_drift')},'demo');\n"
        "assert(!drift.synchronized && drift.message.includes('discord_drift'), 'drift must remain visible');\n"
        "for (const state of ['invalid_stored_policy','command_re_registered','unconfigured']) { const out=accessSaveOutcome({ok:true,data:policy(state)},'demo'); assert(!out.synchronized && out.message.includes(state), state+' must remain distinct'); }\n"
        "for (const data of [{commands:[{command_name:'demo'}]}, {}, null]) { const out=accessSaveOutcome({ok:true,data},'demo'); assert(!out.synchronized && (out.message.includes('unavailable') || out.message.includes('could not be verified')), 'missing metadata must not imply sync'); }\n"
        "assert(!accessSaveOutcome(null,'demo').synchronized, 'failed POST path cannot report sync');\n",
        [("accessSaveOutcome", "accessMessage")],
    )
    assert "const refreshResult = await loadAccessPolicies();" in TEMPLATE
    assert "status.textContent = outcome.message;" in TEMPLATE
    assert "Saved and synchronized." not in TEMPLATE
    save_flow = _function_source("saveAccessPolicy", "fetchAccessRoles")
    assert "if (!response.ok || !data.success)" in save_flow
    assert "status.textContent = failureMessage;" in save_flow
    assert "status.textContent=outcome.message;" not in save_flow
    refresh_flow = _function_source("refreshAccessPolicy", "renderAccessPolicy")
    assert "loadAccessPolicies()" in refresh_flow
    assert "accessSaveOutcome(result, cmd, false)" in refresh_flow


def test_uncatalogued_command_filter_is_fail_closed_and_deduplicated():
    _run_js(
        "const catalog=['balance'];\n"
        "const entries=[{command_name:'future_unknown',category:'U',policy_kind:'unclassified_locked',configurable:false,sync_status:'unconfigured'}, {command_name:'balance',category:'D',policy_kind:'delegable_with_caveats'}, {command_name:'backup_now',category:'A',policy_kind:'excluded'}, {command_name:'legacy_hidden',category:'X',policy_kind:'unsupported_type'}, {command_name:'future_unknown',category:'U',policy_kind:'unclassified_locked'}, {command_name:'</div><script>x</script>',category:'U'}, {category:'U'}, null, {command_name:'   '}];\n"
        "const rows=collectUncataloguedCommands(entries,catalog);\n"
        "if(rows.length!==2 || rows[0].name!=='future_unknown' || !rows[0].duplicate || rows[1].name!=='</div><script>x</script>') throw Error('uncatalogued command filtering failed');\n"
        "if(rows.some(x=>x.name==='backup_now'||x.name==='legacy_hidden'||x.name==='balance')) throw Error('hidden/catalog entries leaked');\n"
        "const hiddenWins=collectUncataloguedCommands([{command_name:'secret',category:'U'},{command_name:'secret',category:'A',policy_kind:'excluded'}],[]); if(hiddenWins.length) throw Error('A exclusion must win duplicates');\n",
        [("collectUncataloguedCommands", "renderUncataloguedCommands")],
    )
    renderer = _function_source("renderUncataloguedCommands", "accessCaveatMessages")
    assert "name.textContent = `/${entry.name}`" in renderer
    assert "No access-mode selector" not in renderer
    assert "access-save" not in renderer
    assert "'unclassified-command-section'" in renderer
    assert "data.orphaned_policies" not in renderer
    css = (ROOT / "dashboard/static/css/command-manager.css").read_text()
    assert ".cmd-uncatalogued-row .cmd-row-name" in css
    assert "overflow-wrap: anywhere" in css
    base = (ROOT / "dashboard/templates/base.html").read_text()
    assert "v='20261204-2'" in base
