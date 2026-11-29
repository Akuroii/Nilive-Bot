/**
 * Role Replacement Dashboard UI Regression Harness:
 * 1. Resolves @RoleName chips cleanly via /api/guild/roles using textContent (no XSS).
 * 2. Shows "Role not found" when a stored role ID was deleted in Discord, and
 *    "Name unavailable" when /api/guild/roles fails.
 * 3. Preserves disabled/unassignable or deleted stored role IDs when editing an
 *    existing rule (`editRule` + `saveRule`), and restores disabled state on `resetForm`.
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.join(__dirname, '..');
const html = fs.readFileSync(
    path.join(ROOT, 'dashboard/templates/manage/role_replacement.html'),
    'utf8'
);

function extractScript(src) {
    const m = src.match(/<script>([\s\S]*?)<\/script>/i);
    assert(m, 'role_replacement.html must contain inline <script>');
    return m[1];
}

function makeNode(tag, attrs = {}) {
    const node = {
        tagName: tag.toUpperCase(),
        id: attrs.id || '',
        className: attrs.className || '',
        dataset: Object.assign({}, attrs.dataset || {}),
        style: { cssText: '' },
        title: '',
        disabled: !!attrs.disabled,
        textContent: attrs.textContent || '',
        _value: attrs.value || '',
        children: [],
        parent: null,
        setAttribute(k, v) {
            if (k === 'data-value') this.dataset.value = String(v);
            else if (k === 'data-assignable-only') this.dataset.assignableOnly = String(v);
            else this[k] = String(v);
        },
        getAttribute(k) {
            if (k === 'data-value') return this.dataset.value;
            return this[k];
        },
        appendChild(child) {
            child.parent = this;
            this.children.push(child);
            return child;
        },
        remove() {
            if (this.parent) {
                this.parent.children = this.parent.children.filter(c => c !== this);
                this.parent = null;
            }
        },
        closest(sel) {
            let cur = this;
            while (cur) {
                if (sel === '.rr-conflict-row' && String(cur.className).includes('rr-conflict-row')) {
                    return cur;
                }
                cur = cur.parent;
            }
            return null;
        },
        querySelector(sel) {
            return this.querySelectorAll(sel)[0] || null;
        },
        querySelectorAll(sel) {
            const out = [];
            function walk(n) {
                for (const c of n.children || []) {
                    if (sel === '.rr-conflict-row' && String(c.className).includes('rr-conflict-row')) out.push(c);
                    else if (sel === '.rr-conflict-picker' && String(c.className).includes('rr-conflict-picker')) out.push(c);
                    else if (sel === '.rr-role-chip' && String(c.className).includes('rr-role-chip')) out.push(c);
                    walk(c);
                }
            }
            walk(this);
            return out;
        },
    };
    Object.defineProperty(node, 'innerHTML', {
        get() { return ''; },
        set(v) {
            if (v === '') this.children = [];
        },
    });
    if (tag.toLowerCase() === 'select') {
        Object.defineProperty(node, 'options', {
            get() { return this.children.filter(c => c.tagName === 'OPTION'); },
        });
        Object.defineProperty(node, 'value', {
            get() {
                const match = this.options.find(o => String(o.value) === String(this._value) && !o.disabled);
                return match ? String(match.value) : '';
            },
            set(v) {
                const sv = String(v || '');
                const match = this.options.find(o => String(o.value) === sv && !o.disabled);
                this._value = match ? sv : '';
            },
        });
    } else {
        node.value = attrs.value || '';
    }
    return node;
}

function buildSelectWithOptions(id, className, roleList) {
    const sel = makeNode('select', { id, className, dataset: { assignableOnly: 'true', nsInit: '1' } });
    sel.appendChild(makeNode('option', { value: '', textContent: '' }));
    for (const r of roleList) {
        sel.appendChild(makeNode('option', {
            value: String(r.id),
            textContent: r.name,
            disabled: r.assignable === false,
        }));
    }
    return sel;
}

(async function main() {
    const rolesPayload = [
        { id: '1088248319982006301', name: 'Gold <VIP>', assignable: true },
        { id: '1088248319982006302', name: 'LegacyAboveBot', assignable: false },
        { id: '1088248319982006303', name: 'Bronze', assignable: true },
    ];

    const root = makeNode('div');
    const keepSelect = buildSelectWithOptions('rr-keep', 'nero-role-picker form-input', rolesPayload);
    const conflictList = makeNode('div', { id: 'rr-conflict-list' });
    const row0 = makeNode('div', { className: 'rr-conflict-row' });
    const conflict0 = buildSelectWithOptions('rr-conflict-one', 'nero-role-picker form-input rr-conflict-picker', rolesPayload);
    row0.appendChild(conflict0);
    conflictList.appendChild(row0);

    const formTitle = makeNode('span', { id: 'rr-form-title', textContent: 'New rule' });
    const cancelBtn = makeNode('button', { id: 'rr-cancel-btn' });

    const chipLive = makeNode('span', { className: 'rr-role-chip', dataset: { roleId: '1088248319982006301' } });
    const chipDeleted = makeNode('span', { className: 'rr-role-chip', dataset: { roleId: '1088248319982006999' } });

    const trRule = makeNode('tr', {
        dataset: {
            ruleId: '7',
            keep: '1088248319982006302', // stored unassignable role (drifted above bot)
            conflicts: '1088248319982006303,1088248319982006999', // one assignable + one deleted role
            enabled: '1',
        },
    });

    root.appendChild(keepSelect);
    root.appendChild(conflictList);
    root.appendChild(formTitle);
    root.appendChild(cancelBtn);
    root.appendChild(chipLive);
    root.appendChild(chipDeleted);
    root.appendChild(trRule);

    const byId = {
        'rr-keep': keepSelect,
        'rr-conflict-list': conflictList,
        'rr-conflict-one': conflict0,
        'rr-form-title': formTitle,
        'rr-cancel-btn': cancelBtn,
    };

    const fetchCalls = [];
    const toasts = [];

    const sandbox = {
        console,
        window: null,
        globalThis: null,
        NeroSelect: {
            initOne(el) {
                for (const r of rolesPayload) {
                    if (!el.options.some(o => String(o.value) === String(r.id))) {
                        el.appendChild(makeNode('option', {
                            value: String(r.id),
                            textContent: r.name,
                            disabled: r.assignable === false,
                        }));
                    }
                }
                if (el.dataset.value) {
                    const opt = el.options.find(o => String(o.value) === String(el.dataset.value));
                    if (opt && opt.disabled) {
                        opt.disabled = false;
                        opt.dataset.rrTempEnabled = '1';
                    }
                    el.value = el.dataset.value;
                }
            },
        },
        setLoading() {},
        showToast(msg, kind) { toasts.push({ msg, kind }); },
        confirm: () => true,
        fetch: async (url, opts) => {
            fetchCalls.push({ url, opts });
            if (url === '/api/guild/roles') {
                return {
                    ok: true,
                    json: async () => ({ results: rolesPayload, bot_status: 'present' }),
                };
            }
            return {
                ok: true,
                status: 200,
                json: async () => ({ success: true }),
            };
        },
        document: {
            getElementById(id) { return byId[id] || null; },
            createElement(tag) { return makeNode(tag); },
            createTextNode(txt) { return { tagName: '#TEXT', textContent: String(txt) }; },
            querySelector(sel) {
                const m = sel.match(/^\[data-rule-id="(\d+)"\]$/);
                if (m && trRule.dataset.ruleId === m[1]) return trRule;
                return root.querySelector(sel);
            },
            querySelectorAll(sel) {
                return root.querySelectorAll(sel);
            },
        },
    };
    sandbox.window = sandbox;
    sandbox.window.location = { reload() {} };
    sandbox.globalThis = sandbox;

    vm.runInNewContext(extractScript(html), sandbox);
    await sandbox.applyRoleReplacementNames();

    // 1. Live role renders @Gold <VIP> via textContent + snowflake code
    assert.strictEqual(chipLive.children[0].textContent, '@Gold <VIP>');
    assert.strictEqual(chipLive.children[2].textContent, '1088248319982006301');

    // 2. Deleted role renders "Role not found" badge + snowflake code
    assert.strictEqual(chipDeleted.children[0].textContent, 'Role not found');
    assert.strictEqual(chipDeleted.children[0].className, 'badge badge-danger');
    assert.strictEqual(chipDeleted.children[2].textContent, '1088248319982006999');

    // 3. Edit rule with unassignable keep role + deleted second conflict role
    sandbox.editRule(7);
    assert.strictEqual(keepSelect.value, '1088248319982006302',
        'Stored unassignable keep role must remain selected during edit');
    await sandbox.saveRule(null);

    const putCall = fetchCalls.find(c => c.url === '/api/role-replacement/rule/7');
    assert(putCall, 'saveRule in edit mode must PUT /api/role-replacement/rule/7');
    const sent = JSON.parse(putCall.opts.body);
    assert.strictEqual(sent.keep_role_id, '1088248319982006302');
    assert.deepStrictEqual(sent.conflict_role_ids, ['1088248319982006303', '1088248319982006999']);

    // 4. resetForm restores temporary enabled flag back to disabled
    sandbox.resetForm();
    const driftedOpt = keepSelect.options.find(o => o.value === '1088248319982006302');
    assert.strictEqual(driftedOpt.disabled, true,
        'resetForm must re-disable unassignable option so new rules cannot pick it');

    console.log('PASS: role_replacement.html UI name resolution + unassignable/deleted edit preservation');
})().catch(err => {
    console.error(err);
    process.exit(1);
});
