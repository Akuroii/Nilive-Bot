/* Group-first access. Display caches never authorize a write. */
window.mountNeroCommandGroups = function () {
    const root = document.getElementById('command-groups');
    if (!root) return;
    if (root._neroCommandGroups) { window.NeroCommandGroups = root._neroCommandGroups; return; }
    const guild = () => String(window.__GUILD_ID__ || '');
    let contextGuild = guild(), data = null, epoch = 0, busy = false, edit = null;
    let rolesValue = null, rolesAt = 0, rolesFlight = null, loadFlight = null, loadedAt = 0;
    const $ = id => root.querySelector('#' + id);
    const headers = json => ({'X-Guild-ID': guild(), ...(json ? {'Content-Type': 'application/json'} : {})});
    function valid(g, e) { return root.isConnected && g === guild() && e === epoch; }
    function context() {
        if (contextGuild !== guild()) {
            contextGuild = guild(); epoch++; data = null; rolesValue = null; rolesFlight = null; loadFlight = null;
            $('group-list').replaceChildren(); $('group-policy-editor').hidden = true; $('group-operation').hidden = true;
        }
    }
    async function roles(force = false) {
        context();
        if (force) { rolesValue = null; rolesAt = 0; }
        if (rolesValue && Date.now() - rolesAt < 20000) return rolesValue;
        if (rolesFlight) return rolesFlight;
        const g = guild(), e = epoch;
        const flight = (async () => {
            const res = await fetch('/api/guild/roles', {headers: headers(false)});
            const value = await res.json();
            if (!valid(g, e)) throw Error('Guild context changed.');
            if (!res.ok || value.error || !Array.isArray(value.results)) throw Error(value.error || 'Roles unavailable.');
            rolesAt = Date.now(); rolesValue = value;
            return value;
        })();
        rolesFlight = flight;
        try { return await flight; } finally { if (rolesFlight === flight) rolesFlight = null; }
    }
    function text(tag, value, className) {
        const node = document.createElement(tag); node.textContent = value;
        if (className) node.className = className;
        return node;
    }
    function button(label, action) {
        const node = text('button', label, 'btn btn-sm btn-secondary'); node.type = 'button'; node.addEventListener('click', action); return node;
    }
    function message(value) { $('group-load-status').textContent = value || ''; }
    function policyLabel(p) {
        if (!p) return 'Existing safe default';
        return p.mode === 'roles' ? 'Selected roles: ' + p.role_ids.map(id => {
            const role = (rolesValue?.results || []).find(r => String(r.id) === id); return role?.text || role?.name || id;
        }).join(', ') : (p.mode === 'everyone' ? 'Everyone' : 'Administrators');
    }
    function receive(value) {
        context();
        if (!root.isConnected || value.guild_id !== guild()) return;
        if (data && value.group_state.revision < data.group_state.revision) return;
        data = value; loadedAt = Date.now();
        if (value._rolesReady) { rolesValue = {results: value._roles}; rolesAt = Date.now(); }
        render();
    }
    function render() {
        if (!data) return;
        const state = data.group_state, list = $('group-list'); list.replaceChildren();
        message(data.runtime_available ? 'Policy snapshot loaded at ' + new Date(loadedAt || Date.now()).toLocaleTimeString() + '. Refresh to detect external Discord changes; every write revalidates live permissions.' : 'Runtime catalog unavailable or outdated. Access writes remain locked. Start/synchronize the bot and refresh.');
        const groups = new Map();
        for (const c of data.commands) { if (!groups.has(c.group)) groups.set(c.group, []); groups.get(c.group).push(c); }
        for (const [group, commands] of groups) {
            const panel = document.createElement('details'); panel.className = 'card'; panel.style.padding = '12px'; panel.style.marginTop = '12px';
            const summary = text('summary', `${group} — ${commands.length} commands · ${commands.filter(c => c.source === 'exception').length} exceptions`); summary.dataset.groupSummary = group; panel.append(summary);
            const policy = text('p', policyLabel(state.groups[group])); policy.dataset.groupPolicy = group; panel.append(policy);
            const editable = commands.some(c => c.configurable);
            const selected = () => Array.from(panel.querySelectorAll('input[data-command-select]:checked')).map(n => n.value);
            if (editable) panel.append(button('Edit group roles', () => openEditor('group', group, [])),
                button('Customize selected', () => openEditor('exception', group, selected())),
                button('Return selected to group', () => preview('inherit', group, selected(), null)));
            const selectAll = document.createElement('input'); selectAll.type = 'checkbox'; selectAll.setAttribute('aria-label', 'Select all configurable commands in ' + group);
            selectAll.addEventListener('change', () => panel.querySelectorAll('input[data-command-select]').forEach(n => { n.checked = selectAll.checked; }));
            if (editable) { const label = document.createElement('label'); label.append(selectAll, text('span', ' Select all configurable commands')); panel.append(label); }
            for (const c of commands) {
                const row = document.createElement('div'); row.dataset.groupCommand = c.command_name; row.style.padding = '8px 0';
                const check = document.createElement('input'); check.type = 'checkbox'; check.value = c.command_name; check.disabled = !c.configurable; check.dataset.commandSelect = ''; check.setAttribute('aria-label', 'Select /' + c.command_name);
                row.append(check, text('strong', ' /' + c.command_name + ' '), text('span', '', 'group-command-state'));
                updateRow(row, c);
                if (c.permission_note) row.append(text('small', ' · ' + c.permission_note));
                for (const caveat of c.caveats || []) row.append(text('small', ' · ' + caveat.message));
                if (c.configurable) {
                    row.append(button('Customize', () => openEditor('exception', group, [c.command_name])));
                    row.append(button('Return to group', () => preview('inherit', group, [c.command_name], null)));
                }
                panel.append(row);
            }
            list.append(panel);
        }
        showOperation();
    }
    function syncLabel(c) {
        const labels = {in_sync:'Synced with Discord', pending_group_sync:'Pending group sync', pending_default_sync:'Pending safe-default sync', invalid_stored_policy:'Invalid saved policy', command_re_registered:'Command re-registered — review', discord_drift:'Discord differs — review', applying:'Applying', pending:'Pending', failed:'Failed', conflict:'Conflict — review', indeterminate:'Unconfirmed — reconcile', needs_authorization:'Authorization required'};
        if (c.sync_status === 'unconfigured') return c.has_custom_overrides ? 'External Discord overrides — review' : 'No saved policy';
        return labels[c.sync_status] || 'Status unavailable — refresh';
    }
    function updateRow(row, c) {
        row.querySelector('.group-command-state').textContent = c.configurable
            ? `${c.source === 'exception' ? 'Custom Exception' : c.source === 'inherited' ? 'Inherited' : 'Safe Default'} · ${syncLabel(c)}`
            : `System Locked${c.runtime_verified ? '' : ' / runtime unverified'} · ${syncLabel(c)}`;
    }
    async function openEditor(action, group, names) {
        if (busy) return;
        if (action !== 'group' && !names.length) { message('Select at least one command.'); return; }
        edit = {action, group, names}; const g = guild(), e = epoch;
        try {
            const options = (await roles()).results;
            if (!valid(g, e)) return;
            const existing = action === 'exception' && names.length === 1 ? data.commands.find(c => c.command_name === names[0])?.stored_policy : null;
            const policy = existing ? {mode: existing.access_mode, role_ids: existing.role_ids} : data.group_state.groups[group];
            $('group-editor-title').textContent = action === 'group' ? group + ' — group policy' : `${group} — ${names.length} custom exception(s)`;
            $('group-mode').querySelector('option[value=default]').hidden = action !== 'group';
            $('group-mode').value = policy?.mode || (action === 'group' ? 'default' : 'roles'); $('group-roles').replaceChildren();
            for (const role of options) {
                if (String(role.id) === g) continue;
                const option = text('option', role.text || role.name || role.id); option.value = String(role.id); option.selected = (policy?.role_ids || []).includes(option.value); $('group-roles').append(option);
            }
            $('group-editor-note').textContent = 'Existing exceptions are preserved when editing a group. System locks, callback checks and channel/block rules always apply.';
            $('group-policy-editor').hidden = false;
        } catch (error) { message(error.message); }
    }
    async function post(path, body) {
        const g = guild(), e = epoch;
        const res = await fetch('/api/commands/groups/' + path, {method: 'POST', headers: headers(true), body: JSON.stringify(body)});
        const value = await res.json();
        if (!valid(g, e) || (value.guild_id && value.guild_id !== g)) throw Error('Guild context changed. Refresh this page.');
        if (!res.ok && !(res.status === 429 && value.operation)) throw Error(value.error || 'Request failed. Refresh before retrying.');
        return value;
    }
    async function preview(action, group, names, policy) {
        if (busy) return;
        busy = true;
        try {
            const result = await post('preview', {action, group, names, ...policy, revision: data.group_state.revision});
            data.group_state.operation = result.operation; data.group_state.revision = result.revision;
            $('group-policy-editor').hidden = true; showOperation();
        } catch (error) { message(error.message); } finally { busy = false; }
    }
    function showOperation() {
        const op = data?.group_state.operation; $('group-operation').hidden = !op;
        if (!op) return;
        const done = op.items.filter(i => i.status === 'synced').length;
        $('group-operation-summary').textContent = `${op.status} — ${done}/${op.items.length} confirmed · ${op.counts.affected} affected · ${op.counts.matching} matching · ${op.counts.exceptions} preserved exceptions · ${op.counts.locked} locked`;
        $('group-operation-items').replaceChildren();
        for (const item of op.items) {
            const row = text('div', '/' + item.name + ' — ' + item.status + (item.error ? ': ' + item.error : ''));
            if (item.confirmation_overrides) row.append(button('Review replacement of user/channel overrides', () => {
                const details = JSON.stringify(item.confirmation_overrides);
                if (window.confirm('Replace these existing Discord overrides for /' + item.name + '? ' + details)) step({retry: true, confirm_command: item.name, confirm_overrides: item.confirmation_overrides});
            }));
            $('group-operation-items').append(row);
        }
        const complete = ['synced', 'cancelled'].includes(op.status);
        $('group-apply').disabled = busy || complete;
        $('group-retry').disabled = busy || complete || op.status === 'preview';
        $('group-cancel').disabled = busy || complete;
        $('group-authorize').hidden = !op.items.some(i => i.status === 'needs_authorization');
        if (data.step_up_oauth_url) $('group-authorize').href = data.step_up_oauth_url;
    }
    async function step(extra = {}) {
        if (busy || !data?.group_state.operation) return;
        busy = true;
        try {
            let next = extra;
            for (let count = 0; count < 100; count++) {
                if (!root.isConnected) break;
                const wait = data.group_state.operation.next_at * 1000 - Date.now();
                if (wait > 0 && !extra.cancel) await new Promise(resolve => setTimeout(resolve, wait));
                const result = await post('step', {operation_id: data.group_state.operation.id, revision: data.group_state.revision, apply: true, ...next});
                data.group_state.operation = result.operation; data.group_state.revision = result.revision;
                const op = result.operation;
                if (result.groups) data.group_state.groups = result.groups;
                for (const item of op.items) {
                    const command = data.commands.find(c => c.command_name === item.name); if (!command) continue;
                    if (item.status === 'synced') {
                        command.source = op.action === 'exception' ? 'exception' : (data.group_state.groups[op.group] ? 'inherited' : 'default');
                        command.sync_status = 'in_sync'; command.stored_policy = item.target ? item.result?.policy : null;
                    } else command.sync_status = item.status;
                    const row = Array.from(root.querySelectorAll('[data-group-command]')).find(n => n.dataset.groupCommand === item.name);
                    if (row) updateRow(row, command);
                }
                root.querySelectorAll('[data-group-summary]').forEach(n => { const cmds = data.commands.filter(c => c.group === n.dataset.groupSummary); n.textContent = `${n.dataset.groupSummary} — ${cmds.length} commands · ${cmds.filter(c => c.source === 'exception').length} exceptions`; });
                root.querySelectorAll('[data-group-policy]').forEach(n => { if (n.dataset.groupPolicy === op.group) n.textContent = policyLabel(data.group_state.groups[op.group]); });
                showOperation(); next = {};
                if (extra.cancel || ['synced', 'cancelled'].includes(op.status) || op.items.some(i => ['needs_authorization', 'indeterminate', 'failed', 'conflict'].includes(i.status))) break;
                await new Promise(resolve => setTimeout(resolve, Math.max(1000, (op.next_at * 1000) - Date.now(), (result.retry_after || 0) * 1000)));
            }
        } catch (error) { message(error.message + ' Operation progress is saved; refresh to resume.'); }
        finally { busy = false; loadedAt = 0; showOperation(); }
    }
    async function refresh() {
        context(); if (busy) return; if (loadFlight) return loadFlight;
        const g = guild(), e = epoch;
        loadFlight = (async () => {
            const res = await fetch('/api/commands/groups?refresh=1', {headers: headers(false)}); const value = await res.json();
            if (!valid(g, e)) return;
            if (!res.ok) throw Error(value.error || 'Policies unavailable.');
            receive(value);
        })();
        try { await loadFlight; } catch (error) { message(error.message); } finally { loadFlight = null; }
    }
    $('group-refresh').onclick = refresh;
    $('group-preview').onclick = () => edit && preview(edit.action, edit.group, edit.names, {mode: $('group-mode').value, role_ids: $('group-mode').value === 'roles' ? Array.from($('group-roles').selectedOptions).map(o => o.value) : []});
    $('group-editor-cancel').onclick = () => { $('group-policy-editor').hidden = true; };
    $('group-apply').onclick = () => step(); $('group-retry').onclick = () => step({retry: true}); $('group-cancel').onclick = () => step({cancel: true});
    window.NeroCommandGroups = {receive, roles, refresh, isActive: () => root.isConnected, fail: value => { loadedAt = 0; message(value); }, cached: () => { context(); return Date.now() - loadedAt < 20000 ? data : null; }};
    root._neroCommandGroups = window.NeroCommandGroups;
};
window.mountNeroCommandGroups();
