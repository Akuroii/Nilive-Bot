#!/usr/bin/env node
'use strict';
// Phase A (Message First) live-UX harness: auto-preview, auto-save, publish
// readiness checklist, and the channel picker — driven through the REAL
// shopdesigner.html template and the real shop-designer.js /
// shop-publications.js modules, with only the HTTP boundary faked.
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { createDom, parseTemplate, findById, materialize } = require('./support/dom_stub.js');

let pass = 0, fail = 0;
function assert(ok, label, detail) {
    if (ok) { pass += 1; console.log('  PASS', label); }
    else { fail += 1; console.log('  FAIL', label, detail || ''); }
}
const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));
function tick() { return sleep(0); }

const rootDir = path.join(__dirname, '..');
const js = (...parts) => path.join(rootDir, 'dashboard', 'static', 'js', ...parts);
const templatePath = path.join(rootDir, 'dashboard', 'templates', 'manage', 'shopdesigner.html');

const products = [
    { id: 5, name: 'Alpha', type: 'custom', price: 20, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: null },
    { id: 7, name: 'Zulu', type: 'title', price: 10, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: null },
];

function previewResponse(content) {
    return {
        success: true,
        preview: {
            mode: 'per_product', content,
            embeds: [],
            action: { kind: 'buttons', style: 'green', entries: [{ product_id: 5, custom_id: 'shop_buy_5', label: 'Buy', emoji: '', style: 'green', free: false }] },
            warnings: [], tokens: { values: {}, used: [] },
        },
    };
}

function bootDesigner() {
    const dom = createDom();
    const pages = {};
    const window = { NERO: { definePage(name, module) { pages[name] = module; } }, __BOT_IDENTITY__: { name: 'Test Bot', avatar: null } };
    const sandbox = { window, document: dom.document, console, setTimeout, clearTimeout, Promise, Object, Array, Math, Date, JSON, Number, String, RegExp, Error, TypeError, Set, Map, Symbol, isFinite, parseInt };
    vm.createContext(sandbox);
    [
        js('embed/model.js'), js('embed/assets.js'), js('embed/store.js'), js('embed/validate.js'),
        js('embed/discord-markdown.js'), js('embed/preview.js'), js('embed/views/rail.js'),
        js('embed/views/inspector.js'), js('shop-publisher.js'), js('shop-designer.js'),
    ].forEach(file => vm.runInContext(fs.readFileSync(file, 'utf8'), sandbox, { filename: path.basename(file) }));

    const tree = parseTemplate(fs.readFileSync(templatePath, 'utf8'));
    const root = materialize(findById(tree, 'sd-root'), dom.document);
    root.setAttribute('data-auto-preview-ms', '10');
    root.setAttribute('data-autosave-ms', '20');
    dom.attach(root);

    const calls = [];
    const pendingPreviews = [];
    const state = { save: null, draftProblems: [] };
    const ctx = {
        on(target, type, handler) { target.addEventListener(type, handler); },
        fetchJSON(url, options) {
            options = options || {};
            const method = options.method || 'GET';
            const body = options.body ? JSON.parse(options.body) : null;
            calls.push({ url, method, body });
            if (url === '/api/shop-publisher/designs' && method === 'POST') {
                if (state.save) return Promise.reject(new Error(state.save));
                return Promise.resolve({
                    success: true,
                    draft_problems: state.draftProblems,
                    design: {
                        id: 41, name: body.name, source_template_name: body.source_template_name || null,
                        design: body.design, created_at: 'now', updated_at: 'now',
                    },
                });
            }
            if (url === '/api/shop-publisher/designs') return Promise.resolve({ success: true, designs: [] });
            if (url === '/api/shop-publisher/catalog') return Promise.resolve({ products, templates: [] });
            if (url === '/api/shop-publisher/categories') return Promise.resolve({ categories: [] });
            if (url === '/api/shop-publisher/preview' && method === 'POST') {
                return new Promise(resolve => pendingPreviews.push({ body, resolve }));
            }
            return Promise.reject(new Error('unexpected request ' + method + ' ' + url));
        },
        isDestroyed() { return false; },
    };
    pages['shop-designer'].init(root, ctx);
    return { root, calls, pendingPreviews, state };
}

async function scenarioAutoPreview() {
    console.log('▶ auto-preview: edits rebuild the preview automatically (no manual button)');
    const a = bootDesigner();
    await tick();
    const available = a.root.querySelector('#sd-available');
    const addProduct = available.querySelectorAll('button').find(b => b.getAttribute('data-add-product') === '5');
    available.dispatch('click', { target: addProduct });
    const mapping = a.root.querySelector('#sd-action-product');
    mapping.value = '5';
    a.root.querySelector('#sd-action-add').dispatch('click');
    assert(a.pendingPreviews.length === 0, 'no preview request fires synchronously on an edit');

    await sleep(60); // auto-preview debounce (10ms) has settled
    assert(a.pendingPreviews.length === 1, 'one debounced auto-preview request fires after the edit settles');
    assert(a.root.querySelector('#sd-design-check-status').getAttribute('data-check-state') === 'checking',
        'the Design Check panel reports the automatic check is running');
    assert(a.root.querySelector('#sd-preview-status').textContent.includes('Loading'),
        'the automatic check shows the loading state in the Design Check panel');
    a.pendingPreviews[0].resolve(previewResponse('Auto welcome'));
    await tick(); await tick();
    assert(a.root.querySelector('#sd-preview-status').textContent.includes('Preview ready'),
        'the auto preview resolves to the normal ready state');
    assert(a.root.querySelector('#sd-design-check-status').getAttribute('data-check-state') === 'valid',
        'the Design Check panel reports the design is valid');

    // Two rapid edits coalesce into ONE request.
    const labelInput = a.root.querySelector('#sd-action-entries').querySelectorAll('input')
        .find(input => input.getAttribute('data-action-field') === 'label');
    labelInput.value = 'One';
    a.root.querySelector('#sd-action-entries').dispatch('input', { target: labelInput });
    labelInput.value = 'Two';
    a.root.querySelector('#sd-action-entries').dispatch('input', { target: labelInput });
    await sleep(60);
    assert(a.pendingPreviews.length === 2, 'rapid successive edits coalesce into a single auto-preview request');

    // No further request fires once the design has settled.
    await sleep(120);
    assert(a.pendingPreviews.length === 2, 'no redundant re-check request fires after the design settles');

    // M2 (D5): there is NO manual Validate/Refresh button — the automatic
    // pipeline is the only driver, and the panel is the only status surface.
    assert(a.root.querySelector('#sd-action-validate') === null, 'no manual Validate button exists anywhere');
    assert(a.root.querySelector('#sd-design-check') !== null && a.root.querySelector('#sd-design-check-status') !== null,
        'the unified Design Check panel is mounted');
}

async function scenarioAutosave() {
    console.log('▶ auto-save: dirty drafts persist themselves and report it');
    const a = bootDesigner();
    a.state.draftProblems = [{ code: 'action_entry_count', path: 'action.entries', message: 'A button action needs 1–25 entries.' }];
    await tick();
    const available = a.root.querySelector('#sd-available');
    const addProduct = available.querySelectorAll('button').find(b => b.getAttribute('data-add-product') === '5');
    available.dispatch('click', { target: addProduct });
    assert(a.root.querySelector('#sd-dirty').hidden === false, 'the draft is marked dirty after an edit');

    await sleep(80); // auto-save debounce (20ms) has settled
    const saves = a.calls.filter(c => c.url === '/api/shop-publisher/designs' && c.method === 'POST');
    assert(saves.length === 1, 'exactly one auto-save request is sent for one settled edit');
    assert(String(saves[0].body.name || '').trim().length > 0, 'the auto-save names a brand-new draft instead of failing the name check');
    // Draft SAVE contract: an incomplete draft saves successfully and the
    // badge says so loudly — success is never claimed before the server
    // confirmed the write, and "not publish-ready" is never hidden.
    assert(a.root.querySelector('#sd-autosave-status').textContent.includes('Auto-saved'),
        'the header badge reports the server-confirmed auto-save');
    assert(a.root.querySelector('#sd-autosave-status').textContent.includes('not publish-ready'),
        'an incomplete draft is saved and visibly marked not publish-ready');
    assert(a.root.querySelector('#sd-dirty').hidden === true, 'the dirty mark clears after the auto-save');

    // A failing auto-save stays visible and keeps the draft dirty.
    a.state.save = 'server said no';
    const addProduct7 = available.querySelectorAll('button').find(b => b.getAttribute('data-add-product') === '7');
    available.dispatch('click', { target: addProduct7 });
    await sleep(80);
    assert(a.root.querySelector('#sd-autosave-status').textContent.includes('Auto-save failed'),
        'a failed auto-save is reported in the badge');
    assert(a.root.querySelector('#sd-dirty').hidden === false, 'a failed auto-save keeps the draft dirty');

    // Once the draft is complete, the plain success badge returns.
    a.state.save = null;
    a.state.draftProblems = [];
    const mapping = a.root.querySelector('#sd-action-product');
    mapping.value = '5';
    a.root.querySelector('#sd-action-add').dispatch('click');
    await sleep(80);
    assert(a.root.querySelector('#sd-autosave-status').textContent === 'Auto-saved ✓',
        'a complete draft auto-saves with the plain success badge');
}

function bootPublications(channelsReply) {
    const dom = createDom();
    const win = {
        __CSRF_TOKEN__: 'csrf',
        confirm: () => true,
        fetch: null,
    };
    const calls = [];
    const deferred = [];
    win.fetch = (url, init) => {
        calls.push({ url, init });
        if (url === '/api/guild/channels') {
            return channelsReply instanceof Error
                ? Promise.reject(channelsReply)
                : Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ results: channelsReply }) });
        }
        return new Promise(resolve => deferred.push({ url, resolve: (body, ok = true, status = 200) =>
            resolve({ ok, status, json: () => Promise.resolve(body) }) }));
    };
    const tree = parseTemplate(fs.readFileSync(templatePath, 'utf8'));
    const root = materialize(findById(tree, 'sd-root'), dom.document);
    dom.attach(root);
    // The Publish panel now asks the server for authoritative readiness after
    // every save/selection change, so the stub answers that read route too.
    win.serverReadiness = {};
    win.fetch = ((base) => (url, init) => {
        if (/\/readiness$/.test(String(url))) {
            const designId = String(url).split('/designs/')[1].split('/')[0];
            const reply = win.serverReadiness[designId] || { success: true, ready: true, blocking_errors: [] };
            calls.push({ url, init });
            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(reply) });
        }
        return base(url, init);
    })(win.fetch);
    const sandbox = { window: win, document: dom.document, fetch: win.fetch, Promise, Number, String, Object, Array, Error, TypeError, RegExp, Math, JSON, console, setTimeout, clearTimeout };
    vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(js('shop-publications.js'), 'utf8'), sandbox, { filename: 'shop-publications.js' });
    return { root, calls, deferred, document: dom.document, serverReadiness: win.serverReadiness };
}

async function scenarioReadinessAndPicker() {
    console.log('▶ publish readiness + channel picker: no gate is ever silent');
    const snowflake = '1088248319982006322';
    const a = bootPublications([{ id: snowflake, text: 'shop' }, { id: '1088248319982006323', text: 'general' }]);
    const button = a.root.querySelector('#sd-publication-publish');
    const picker = a.root.querySelector('#sd-publish-channel-picker');
    const channel = a.root.querySelector('#sd-publication-channel');
    const readiness = a.root.querySelector('#sd-readiness');
    const reason = a.root.querySelector('#sd-publish-reason');

    assert(button.disabled === true, 'Publish starts disabled with no design selected');
    const initial = readiness.children.map(li => li.textContent).join(' | ');
    assert(initial.includes('Select a saved design first'), 'the checklist names the blocking reason in plain language');
    assert(String(button.title || '').length > 0, 'the disabled Publish button carries the reason as its tooltip');
    assert(reason.textContent.length > 0, 'the readiness line explains the gate instead of leaving it silent');

    // Channel picker loads lazily on first interaction and fills the ID input.
    picker.dispatch('mousedown');
    await tick(); await tick();
    const channelCalls = a.calls.filter(c => c.url === '/api/guild/channels');
    assert(channelCalls.length === 1, 'the channel list is requested once on first interaction');
    assert(picker.children.length === 3, 'the picker lists the placeholder plus the two text channels');
    picker.value = snowflake;
    picker.dispatch('change');
    assert(channel.value === snowflake, 'choosing a channel fills the numeric channel ID input');
    const afterPick = readiness.children.map(li => li.textContent).join(' | ');
    assert(afterPick.includes('is a valid channel ID'), 'the checklist confirms the picked channel');

    // Selecting a design loads its publication list, then the gate opens.
    const select = a.root.querySelector('#sd-design-select');
    select.value = '3';
    select.dispatch('change');
    const listReq = a.deferred.shift();
    assert(listReq && listReq.url.includes('/designs/3/publications'), 'the publication list request goes out for the selected design');
    listReq.resolve({ success: true, publications: [] });
    await tick(); await tick();
    assert(button.disabled === false, 'Publish becomes available once the saved design and channel are ready');
    const ready = readiness.children.map(li => li.textContent).join(' | ');
    assert(ready.includes('No pending or uncertain publication blocks'), 'the checklist reports a clean publish path');
    assert(ready.includes('server confirms this saved design is publish-ready') ||
        ready.includes('Re-checking publish readiness') ||
        ready.includes('re-checked on the server'),
        'readiness is stated from a server answer, never silence', ready);
    assert(reason.textContent.includes('Ready to publish'), 'the readiness line states the design can be published');

    // Draft SAVE contract: server-derived completeness travels on the option
    // and is stated in the checklist (never trusted — the server re-validates).
    const option = a.document.createElement('option');
    option.value = '4';
    option.draftProblems = JSON.stringify([{ code: 'action_entry_count', path: 'action.entries', message: 'A button action needs 1–25 entries.' }]);
    select.appendChild(option);
    a.serverReadiness['4'] = {
        success: true, ready: false,
        blocking_errors: [{ code: 'action_entry_count', path: 'action.entries', message: 'A button action needs 1–25 entries.' }],
    };
    select.value = '4';
    select.dispatch('change');
    const listReq2 = a.deferred.shift();
    listReq2.resolve({ success: true, publications: [] });
    await tick(); await tick(); await tick();
    const draftReady = readiness.children.map(li => li.textContent).join(' | ');
    assert(draftReady.includes('not publish-ready') || draftReady.includes('Not publish-ready'),
        'an incomplete saved design is called out in the readiness checklist', draftReady);
    assert(reason.textContent.includes('Not publish-ready'), 'the readiness line explains why publishing would be refused');
}

async function scenarioPickerFailure() {
    console.log('▶ channel picker degrades to manual ID entry on failure');
    const a = bootPublications(new Error('network down'));
    const picker = a.root.querySelector('#sd-publish-channel-picker');
    picker.dispatch('mousedown');
    await tick(); await tick();
    assert(picker.children.length === 1 && String(picker.children[0].textContent).includes('Channel list unavailable'),
        'a failed channel load degrades to a manual-ID placeholder instead of a blank picker');
}

(async function main() {
    await scenarioAutoPreview();
    await scenarioAutosave();
    await scenarioReadinessAndPicker();
    await scenarioPickerFailure();
    console.log(`\n${pass}/${pass + fail} checks passed.`);
    // Let any pending debounce timers from the scenarios fire harmlessly before
    // the process exits, so their caught failures cannot race the summary.
    await sleep(120);
    process.exit(fail === 0 ? 0 : 1);
})().catch(err => { console.error(err); process.exit(1); });
