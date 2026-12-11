/* Command Visibility. Display caches never authorize a write. */
window.mountNeroCommandGroups = function () {
    const root = document.getElementById('command-groups');
    if (!root) return;
    if (root._neroCommandGroups) { window.NeroCommandGroups = root._neroCommandGroups; return; }
    const guild = () => String(window.__GUILD_ID__ || '');
    let contextGuild = guild(), data = null, epoch = 0, busy = false, edit = null;
    let rolesValue = null, rolesAt = 0, rolesFlight = null, loadFlight = null, loadedAt = 0;
    let selectedCategory = root.closest('#command-manager-page')?.dataset.defaultCategory || null;
    let searchTerm = '';
    let editSingleCommand = null;
    const $ = id => root.querySelector('#' + id);
    const headers = json => ({'X-Guild-ID': guild(), ...(json ? {'Content-Type': 'application/json'} : {})});
    function valid(g, e) { return root.isConnected && g === guild() && e === epoch; }
    function context() {
        if (contextGuild !== guild()) {
            contextGuild = guild(); epoch++; data = null; rolesValue = null; rolesFlight = null; loadFlight = null;
            $('group-list').replaceChildren(); $('group-policy-editor').hidden = true; $('group-operation').hidden = true;
            $('cv-toolbar').hidden = true; $('cv-bulk-bar').hidden = true;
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
    function button(label, action, className) {
        const node = text('button', label, className || 'btn btn-sm btn-secondary'); node.type = 'button'; node.addEventListener('click', action); return node;
    }
    function message(value) { $('group-load-status').textContent = value || ''; }

    // Plain-language audience text for an explicit policy object (never
    // called with a command that has no policy at all — see audienceLabel).
    function policyLabel(p) {
        if (!p) return null;
        if (p.mode === 'roles') {
            return 'Specific roles: ' + (p.role_ids || []).map(id => {
                const role = (rolesValue?.results || []).find(r => String(r.id) === id); return role?.text || role?.name || id;
            }).join(', ');
        }
        if (p.mode === 'everyone') return 'Everyone';
        return 'Administrators only';
    }
    // The audience a command actually resolves to right now: its own
    // override, else its category's policy, else Discord's native default.
    function audienceLabel(c) {
        // Only Server Owner (command_toggles.owner_only) is authoritative when
        // set: the bot's execution gate bypasses access policy entirely for
        // it, so it must win here too, before configurable/locked or any
        // stored policy — this is the actual effective audience, not a guess.
        if (c.legacy_owner_only) return 'Only Server Owner';
        if (!c.configurable) return c.locked_mode === 'administrators' ? 'Administrators only (locked)' : 'Locked';
        const own = c.stored_policy ? {mode: c.stored_policy.access_mode, role_ids: c.stored_policy.role_ids} : null;
        const label = policyLabel(own) || policyLabel(data.group_state.groups[c.group]);
        if (label) return label;
        return c.effective_restriction?.restricted ? 'Administrators only (Discord default)' : 'Everyone (Discord default)';
    }
    // Most commands need no status line at all. Only surface one when it
    // genuinely needs the user's attention.
    const ATTENTION_LABELS = {
        failed: 'Save failed — try again',
        conflict: 'Conflict with Discord — review',
        indeterminate: 'Unconfirmed — reconcile',
        needs_authorization: 'Needs Discord re-authorization',
        command_re_registered: 'Command changed on Discord — review',
        discord_drift: 'Discord shows something different — review',
        invalid_stored_policy: 'Saved setting is invalid — review',
    };
    function attentionLabel(c) {
        if (ATTENTION_LABELS[c.sync_status]) return ATTENTION_LABELS[c.sync_status];
        if (c.sync_status === 'unconfigured' && c.has_custom_overrides) return 'Set directly in Discord — review';
        return null;
    }
    function receive(value) {
        context();
        if (!root.isConnected || value.guild_id !== guild()) return;
        if (data && value.group_state.revision < data.group_state.revision) return;
        data = value; loadedAt = Date.now();
        if (value._rolesReady) { rolesValue = {results: value._roles}; rolesAt = Date.now(); }
        render();
    }
    function groupedCommands() {
        const groups = new Map();
        for (const c of data.commands) { if (!groups.has(c.group)) groups.set(c.group, []); groups.get(c.group).push(c); }
        return groups;
    }
    function ensureCategorySelect(groups) {
        const select = $('cv-category');
        const names = Array.from(groups.keys());
        const current = Array.from(select.options).map(o => o.value);
        const changed = current.length !== names.length || names.some((n, i) => current[i] !== n);
        if (changed) {
            select.replaceChildren(...names.map(name => {
                const opt = text('option', `${name} (${groups.get(name).length})`); opt.value = name; return opt;
            }));
        }
        if (!selectedCategory || !groups.has(selectedCategory)) selectedCategory = names[0] || null;
        select.value = selectedCategory || '';
    }
    function render() {
        if (!data) return;
        $('group-load-status').hidden = false;
        message(data.runtime_available
            ? 'Loaded at ' + new Date(loadedAt || Date.now()).toLocaleTimeString() + '. Refresh to pick up changes made directly in Discord.'
            : "Command Visibility can't load right now — the bot hasn't reported in yet. Refresh in a moment.");
        if (!data.runtime_available) { $('cv-toolbar').hidden = true; $('cv-bulk-bar').hidden = true; $('group-list').replaceChildren(); showOperation(); return; }
        const groups = groupedCommands();
        ensureCategorySelect(groups);
        $('cv-toolbar').hidden = false;
        const list = $('group-list'); list.replaceChildren();
        const commands = (groups.get(selectedCategory) || []).filter(c =>
            !searchTerm || c.command_name.toLowerCase().includes(searchTerm) || (c.description || '').toLowerCase().includes(searchTerm));
        for (const c of commands) {
            const row = document.createElement('div'); row.className = 'cv-row'; row.dataset.groupCommand = c.command_name;
            const left = document.createElement('div'); left.className = 'cv-row-main';
            if (c.configurable) {
                const check = document.createElement('input'); check.type = 'checkbox'; check.value = c.command_name; check.dataset.commandSelect = '';
                check.setAttribute('aria-label', 'Select /' + c.command_name);
                check.addEventListener('change', updateBulkBar);
                left.append(check);
            }
            left.append(text('strong', '/' + c.command_name, 'cv-row-name'));
            if (c.legacy_active_restricted) {
                const adv = button('Advanced restrictions active', () => openAdvanced(c.command_name), 'cv-advanced-pill');
                left.append(adv);
            }
            row.append(left);
            const right = document.createElement('div'); right.className = 'cv-row-audience';
            right.append(text('span', audienceLabel(c), 'cv-audience-text'));
            const attn = attentionLabel(c);
            if (attn) right.append(text('span', attn, 'cv-attention-text'));
            if (c.configurable) {
                right.append(button('Change…', () => openEditor('exception', c.group, [c.command_name])));
                if (c.source === 'exception') right.append(button('Use category default', () => preview('inherit', c.group, [c.command_name], null)));
            }
            row.append(right);
            list.append(row);
        }
        if (!commands.length) list.append(text('p', searchTerm ? 'No commands match your search in this category.' : 'No commands in this category.', 'text-muted text-sm'));
        updateBulkBar();
        showOperation();
    }
    function selectedNames() {
        return Array.from(root.querySelectorAll('input[data-command-select]:checked')).map(n => n.value);
    }
    function updateBulkBar() {
        const n = selectedNames().length;
        $('cv-bulk-bar').hidden = n === 0;
        if (n) $('cv-bulk-count').textContent = `${n} command${n === 1 ? '' : 's'} selected`;
    }
    async function openAdvanced(cmd) {
        if (window.toggleEditPanel) await window.toggleEditPanel(cmd);
        const details = document.querySelector(`#edit-fields-${cmd} .cmd-advanced-restrictions`);
        if (details) { details.open = true; details.scrollIntoView({behavior: 'smooth', block: 'start'}); }
    }
    function refreshEditorMode() {
        const mode = $('group-mode').value;
        $('group-roles-wrap').hidden = mode !== 'roles';
        $('group-owner-only-note').hidden = mode !== 'owner_only';
        $('group-editor-note').hidden = mode === 'owner_only';
        // A helpful hint only — the server independently enforces this and
        // does not trust this flag; see _is_actual_guild_owner.
        const isOwner = typeof window !== 'undefined' && window.__IS_ACTUAL_GUILD_OWNER__;
        const changesOwnerOnly = mode === 'owner_only' || !!editSingleCommand?.legacy_owner_only;
        $('group-preview').disabled = changesOwnerOnly && !isOwner;
        $('group-owner-only-note').textContent = isOwner
            ? 'Discord Administrators may still see this command in Discord, but Nero will reject their attempt to run it. Only the actual server owner can turn this on, change it, or remove it.'
            : "Discord Administrators may still see this command in Discord, but Nero will reject their attempt to run it. Only this server's actual owner can turn this on, change it, or remove it — not you, in this session.";
    }
    async function openEditor(action, group, names) {
        if (busy) return;
        if (action !== 'group' && !names.length) { message('Select at least one command first.'); return; }
        edit = {action, group, names}; const g = guild(), e = epoch;
        try {
            const options = (await roles()).results;
            if (!valid(g, e)) return;
            const single = names.length === 1 ? data.commands.find(c => c.command_name === names[0]) : null;
            editSingleCommand = single || null;
            const existing = action === 'exception' ? single?.stored_policy : null;
            const policy = existing ? {mode: existing.access_mode, role_ids: existing.role_ids} : data.group_state.groups[group];
            $('group-editor-title').textContent = action === 'group'
                ? `${group} — apply to whole category`
                : (names.length === 1 ? `/${names[0]}` : `${names.length} commands`) + ' — who can use this';
            $('group-mode').querySelector('option[value=default]').hidden = action !== 'group';
            // Only Server Owner is a single-command setting (see setOwnerOnly) —
            // offered only when editing exactly one command, never in bulk.
            $('group-mode').querySelector('option[value=owner_only]').hidden = names.length !== 1;
            $('group-mode').value = (single?.legacy_owner_only ? 'owner_only' : null) || policy?.mode || (action === 'group' ? 'default' : 'roles');
            $('group-roles').replaceChildren();
            for (const role of options) {
                if (String(role.id) === g) continue;
                const option = text('option', role.text || role.name || role.id); option.value = String(role.id); option.selected = (policy?.role_ids || []).includes(option.value); $('group-roles').append(option);
            }
            $('group-editor-note').textContent = action === 'group'
                ? 'Commands already set individually in this category keep their own setting unless you also select them above.'
                : 'Locked commands and advanced restrictions (blocked roles, channels) are unaffected by this.';
            refreshEditorMode();
            $('group-policy-editor').hidden = false;
        } catch (error) { message(error.message); }
    }
    async function setOwnerOnly(cmd, enabled) {
        try {
            const res = await fetch('/api/commands/owner-only/' + encodeURIComponent(cmd), {
                method: 'POST', headers: headers(true), body: JSON.stringify({owner_only: enabled}),
            });
            const value = await res.json();
            if (!res.ok || !value.success) { message(value.error || 'Could not update Only Server Owner.'); return false; }
            const command = data.commands.find(c => c.command_name === cmd);
            if (command) command.legacy_owner_only = enabled;
            return true;
        } catch (error) { message(error.message); return false; }
    }
    async function saveEditor() {
        if (!edit || busy) return;
        const mode = $('group-mode').value;
        if (mode === 'owner_only') {
            if (edit.names.length !== 1) { message('Only Server Owner can only be set for one command at a time.'); return; }
            if (await setOwnerOnly(edit.names[0], true)) { $('group-policy-editor').hidden = true; render(); }
            return;
        }
        // Switching a command away from Only Server Owner must clear it first.
        // Only the real guild owner can — the server enforces that
        // independently of this UI, so a non-owner's attempt stops right
        // here with the server's own error, before any audience change.
        const single = edit.names.length === 1 ? data.commands.find(c => c.command_name === edit.names[0]) : null;
        if (single?.legacy_owner_only) {
            if (!(await setOwnerOnly(edit.names[0], false))) return;
        }
        preview(edit.action, edit.group, edit.names, {
            mode, role_ids: mode === 'roles' ? Array.from($('group-roles').selectedOptions).map(o => o.value) : [],
        });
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
        const attention = op.items.filter(i => ['needs_authorization', 'indeterminate', 'failed', 'conflict'].includes(i.status));
        const complete = ['synced', 'cancelled'].includes(op.status);
        if (op.status === 'cancelled') $('group-operation-summary').textContent = 'Cancelled.';
        else if (complete && !attention.length) $('group-operation-summary').textContent = `Saved — ${done} of ${op.items.length} command${op.items.length === 1 ? '' : 's'} updated.`;
        else if (attention.length) $('group-operation-summary').textContent = `Needs attention — ${attention.length} of ${op.items.length} command${op.items.length === 1 ? '' : 's'}.`;
        else $('group-operation-summary').textContent = `Saving — ${done} of ${op.items.length} done…`;
        $('group-operation-items').replaceChildren();
        const ITEM_LABELS = {synced: 'Done', applying: 'Applying…', pending: 'Waiting…', ...ATTENTION_LABELS};
        for (const item of op.items) {
            const plain = ITEM_LABELS[item.status] || item.status;
            const row = text('div', '/' + item.name + ' — ' + plain + (item.error ? ': ' + item.error : ''));
            if (item.confirmation_overrides) row.append(button('Review replacement of existing Discord settings', () => {
                const details = JSON.stringify(item.confirmation_overrides);
                if (window.confirm('Replace these existing Discord overrides for /' + item.name + '? ' + details)) step({retry: true, confirm_command: item.name, confirm_overrides: item.confirmation_overrides});
            }));
            $('group-operation-items').append(row);
        }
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
                }
                showOperation(); next = {};
                if (extra.cancel || ['synced', 'cancelled'].includes(op.status) || op.items.some(i => ['needs_authorization', 'indeterminate', 'failed', 'conflict'].includes(i.status))) break;
                await new Promise(resolve => setTimeout(resolve, Math.max(1000, (op.next_at * 1000) - Date.now(), (result.retry_after || 0) * 1000)));
            }
        } catch (error) { message(error.message + ' Progress is saved; refresh to resume.'); }
        finally { busy = false; loadedAt = 0; render(); }
    }
    async function refresh() {
        context(); if (busy) return; if (loadFlight) return loadFlight;
        const g = guild(), e = epoch;
        loadFlight = (async () => {
            const res = await fetch('/api/commands/groups?refresh=1', {headers: headers(false)}); const value = await res.json();
            if (!valid(g, e)) return;
            if (!res.ok) throw Error(value.error || 'Command Visibility unavailable.');
            receive(value);
        })();
        try { await loadFlight; } catch (error) { message(error.message); } finally { loadFlight = null; }
    }
    $('group-refresh').onclick = refresh;
    $('cv-category').onchange = (e) => { selectedCategory = e.target.value; render(); };
    $('cv-search').oninput = (e) => { searchTerm = e.target.value.trim().toLowerCase(); render(); };
    $('cv-apply-category').onclick = () => selectedCategory && openEditor('group', selectedCategory, []);
    $('cv-bulk-change').onclick = () => selectedCategory && openEditor('exception', selectedCategory, selectedNames());
    $('group-mode').onchange = refreshEditorMode;
    $('group-preview').onclick = () => saveEditor();
    $('group-editor-cancel').onclick = () => { $('group-policy-editor').hidden = true; };
    $('group-apply').onclick = () => step(); $('group-retry').onclick = () => step({retry: true}); $('group-cancel').onclick = () => step({cancel: true});
    window.NeroCommandGroups = {receive, roles, refresh, isActive: () => root.isConnected, fail: value => { loadedAt = 0; message(value); }, cached: () => { context(); return Date.now() - loadedAt < 20000 ? data : null; }};
    root._neroCommandGroups = window.NeroCommandGroups;
};
window.mountNeroCommandGroups();
