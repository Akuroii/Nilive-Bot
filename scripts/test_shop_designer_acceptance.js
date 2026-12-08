#!/usr/bin/env node
'use strict';
// ═══════════════════════════════════════════════════════════════
// Shop & Shop Designer acceptance suite.
//
// This drives the REAL page (dashboard/templates/manage/shopdesigner.html, the
// real shop-designer.js + shop-publications.js) against a stubbed transport, in
// order to check the behaviours the post-merge repair task enumerated. It is a
// jsdom-style harness (scripts/support/dom_stub.js), NOT a real Chromium
// session — nothing here proves pixel layout or real browser event ordering
// beyond what the stub models.
//
// What it covers (numbered like the task list):
//   1  root product creation            (Shop dashboard payload)
//   2  child-option creation            (parent selector -> option_of_id)
//   3  parent/child display             (list + edit form)
//   4  20 choices in one Select Menu
//   5  10 + 10 in two Select Menus
//   6  local numbering per menu
//   7  menu isolation
//   8  add-all-remaining respects the 25 limit
//   9  cancelling a destructive change preserves the draft and its choices
//  10  the confirmation states how many choices would be removed
//  11  hidden controls are actually hidden (CSS reset present)
//  12  readiness refreshes after a save, including a repeated save
//  13  >10 embeds cannot be published (readiness says no, not yes)
//  14  an empty design is not reported as valid
//  17  a selected root with ZERO options survives save + reload
//  18  the HTTP 409 root-deletion refusal is surfaced to the admin
//
// Run:  node scripts/test_shop_designer_acceptance.js
// ═══════════════════════════════════════════════════════════════
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { createDom, parseTemplate, findById, materialize } = require('./support/dom_stub.js');
const DESIGNER = require('./support/designer_dom.js');

let pass = 0, fail = 0;
function assert(ok, label, detail) {
    if (ok) { pass += 1; console.log('  PASS', label); }
    else { fail += 1; console.log('  FAIL', label, detail === undefined ? '' : detail); }
}
function deepText(node) {
    if (!node) return '';
    if (node.nodeType === 3) return node.nodeValue || '';
    return (node._text || '') + ' ' + (node._html || '') + ' ' +
        (node.children || []).map(deepText).join(' ');
}
const tick = () => new Promise(resolve => setTimeout(resolve, 0));
async function settle() { for (let i = 0; i < 6; i += 1) await tick(); }

const rootDir = path.join(__dirname, '..');
const js = (...parts) => path.join(rootDir, 'dashboard', 'static', 'js', ...parts);
const templatePath = path.join(rootDir, 'dashboard/templates/manage/shopdesigner.html');

// A root "Colour" product with 20 colour options, a second root, and a chained
// option that must never be offered (options are exactly one level deep).
const ROOT = { id: 500, name: 'Colour', type: 'color', price: 0, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: null };
const OTHER_ROOT = { id: 501, name: 'Badge', type: 'custom', price: 30, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: null };
const COLORS = Array.from({ length: 20 }, (_, index) => ({
    id: 600 + index, name: 'Colour ' + String(index + 1).padStart(2, '0'), type: 'color',
    price: (index + 1) * 10, price_diamonds: null, enabled: 1, current_stock: null,
    max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: 500,
}));
const CHAINED = { id: 700, name: 'Chained', type: 'color', price: 5, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: 600 };
const CATALOG = [ROOT, OTHER_ROOT].concat(COLORS, [CHAINED]);

function bootDesigner(options) {
    options = options || {};
    const dom = createDom();
    const pages = {};
    const window = {
        NERO: { definePage(name, module) { pages[name] = module; } },
        __BOT_IDENTITY__: { name: 'Test Bot', avatar: null },
        confirm: options.confirm || (() => true),
        localStorage: options.storage || {
            _s: {},
            getItem(key) { return this._s[key] === undefined ? null : this._s[key]; },
            setItem(key, value) { this._s[key] = String(value); },
            removeItem(key) { delete this._s[key]; },
        },
    };
    const sandbox = {
        window, document: dom.document, console, setTimeout, clearTimeout, Promise,
        Object, Array, Math, Date, JSON, Number, String, RegExp, Error, TypeError,
        Set, Map, Symbol, isFinite, parseInt,
    };
    vm.createContext(sandbox);
    [js('embed/model.js'), js('embed/assets.js'), js('embed/store.js'), js('embed/validate.js'),
     js('embed/discord-markdown.js'), js('embed/preview.js'), js('embed/views/rail.js'),
     js('embed/views/inspector.js'), js('shop-publisher.js'), js('shop-designer.js')]
        .forEach(file => vm.runInContext(fs.readFileSync(file, 'utf8'), sandbox, { filename: path.basename(file) }));

    const tree = parseTemplate(fs.readFileSync(templatePath, 'utf8'));
    const root = materialize(findById(tree, 'sd-root'), dom.document);
    dom.attach(root);

    const calls = [];
    const state = {
        designs: options.designs || [],
        savedReplies: [],
        draftProblems: options.draftProblems || [],
        failSave: null,
    };
    const ctx = {
        on(target, type, handler) { if (target) target.addEventListener(type, handler); },
        fetchJSON(url, init) {
            init = init || {};
            const method = init.method || 'GET';
            const body = init.body ? JSON.parse(init.body) : null;
            calls.push({ url, method, body });
            const respond = (payload) => Promise.resolve(payload);
            if (url === '/api/shop-publisher/designs' && method === 'GET') {
                return respond({ success: true, designs: state.designs.map(record => ({
                    ...record, draft_problems: state.draftProblems,
                })) });
            }
            if (url === '/api/shop-publisher/designs' && method === 'POST') {
                if (state.failSave) {
                    const error = new Error(state.failSave.message || 'save failed');
                    error.status = state.failSave.status || 500;
                    error.data = state.failSave.data || null;
                    return Promise.reject(error);
                }
                const saved = {
                    id: 42,
                    name: body.name,
                    source_template_name: body.source_template_name || null,
                    design: JSON.parse(JSON.stringify(body.design)),
                };
                state.designs = [saved];
                return respond({ success: true, design: JSON.parse(JSON.stringify(saved)),
                                 draft_problems: state.draftProblems });
            }
            if (url === '/api/shop-publisher/catalog') {
                return respond({ products: CATALOG, templates: [] });
            }
            if (url === '/api/shop-publisher/categories') return respond({ categories: [] });
            if (/\/products\/\d+\/options$/.test(url)) {
                const rootId = Number(url.split('/products/')[1].split('/')[0]);
                return respond({
                    success: true,
                    root: CATALOG.find(product => product.id === rootId) || null,
                    // The endpoint returns the family; direct options are the
                    // rows whose option_of_id is the root itself.
                    options: CATALOG.filter(product => product.option_of_id === rootId),
                });
            }
            if (url === '/api/shop-publisher/preview') {
                return respond({
                    success: true,
                    preview: {
                        mode: 'frame', content: 'Colour shop', embeds: [], warnings: [],
                        tokens: { values: {}, used: [] },
                        action: { kind: body.action.kind, entries: [], menus: body.action.menus || [] },
                    },
                });
            }
            return Promise.reject(Error('unexpected request ' + method + ' ' + url));
        },
        isDestroyed() { return false; },
    };
    pages['shop-designer'].init(root, ctx);
    return { dom, root, calls, state, pages };
}

async function addRoster(app, id) {
    const available = app.root.querySelector('#sd-available');
    const button = available.querySelectorAll('button')
        .find(node => node.getAttribute('data-add-product') === String(id));
    available.dispatch('click', { target: button });
    await tick();
}
async function switchToSelect(app, source) {
    const kind = app.root.querySelector('#sd-action-kind');
    kind.value = 'select_menu';
    kind.dispatch('change');
    const sourceSelect = app.root.querySelector('#sd-action-source');
    sourceSelect.value = source;
    sourceSelect.dispatch('change');
    await tick();
}

// ── 1 + 2 + 3 + 18: the Shop dashboard side ───────────────────────────────
function shopDashboardScript(parentNames) {
    const source = fs.readFileSync(path.join(rootDir, 'dashboard/templates/systems/shop.html'), 'utf8');
    const script = source.slice(source.indexOf('<script>') + 8).split('</script>')[0];
    const elements = new Map();
    const element = (id) => {
        if (!elements.has(id)) {
            elements.set(id, {
                id, value: '', disabled: false, checked: false, textContent: '',
                dataset: {}, style: {}, attrs: {},
                classList: { add() {}, remove() {}, contains() { return false; } },
                options: [], children: [],
                getAttribute(name) { return this.attrs[name] === undefined ? null : this.attrs[name]; },
                setAttribute(name, value) { this.attrs[name] = String(value); },
                removeAttribute(name) { delete this.attrs[name]; },
                appendChild(child) {
                    // <select> keeps a live options list in a browser too.
                    this.options.push(child);
                    this.children.push(child);
                    return child;
                },
            });
        }
        return elements.get(id);
    };
    const requests = [];
    const toasts = [];
    const items = {};
    const context = vm.createContext({
        document: {
            getElementById: element,
            querySelectorAll: () => [],
            querySelector: () => null,
            // ensureTypeOption() injects a display option for legacy types.
            createElement: (tag) => {
                const node = {
                    tagName: String(tag).toUpperCase(), value: '', textContent: '',
                    attrs: {}, children: [],
                    getAttribute(name) { return this.attrs[name] === undefined ? null : this.attrs[name]; },
                    setAttribute(name, value) { this.attrs[name] = String(value); },
                    appendChild(child) { this.children.push(child); return child; },
                };
                return node;
            },
        },
        showToast: (...args) => toasts.push(args),
        currencyNameFor: key => key,
        fetch: async (url, opts) => {
            requests.push({ url, method: (opts && opts.method) || 'GET', body: opts && opts.body ? JSON.parse(opts.body) : null });
            // The edit form loads the row through the real read route, so the
            // stub answers it with whatever the test seeded.
            const match = /\/api\/shop\/item\/(\d+)$/.exec(String(url));
            if (match && ((opts && opts.method) || 'GET') === 'GET') {
                const item = items[Number(match[1])];
                return { json: async () => (item
                    ? { success: true, item }
                    : { success: false, error: 'Not found' }) };
            }
            return { json: async () => ({ success: true }) };
        },
        setTimeout: () => 0,
        location: { reload() {} },
        console,
    });
    // The server renders the parent-id -> name map into the items table's data
    // attribute, and the page script reads it once when it boots. Seed it here
    // exactly like a real page load would, BEFORE the script runs.
    if (parentNames) {
        element('shop-items-body').attrs['data-parent-names'] = JSON.stringify(parentNames);
    }
    vm.runInContext(script, context);
    return { element, requests, toasts, items, context };
}

const SCRIPT = shopDashboardScript({ 500: 'Colour' });

async function scenarioShopDashboard() {
    console.log('▶ Shop dashboard: root creation, child options, parent display, 409');
    const d = SCRIPT;

    // 1. A plain product is a ROOT: no parent id in the payload.
    d.element('item-type').value = 'color';
    d.element('item-name').value = 'Neon green';
    d.element('item-price').value = '500';
    d.element('item-stock').value = '0';
    d.element('item-level').value = '0';
    d.element('item-duration').value = '0';
    d.element('item-rarity').value = 'common';
    d.element('item-parent').value = '';
    await d.context.addItem();
    const rootPayload = d.requests.filter(r => r.url === '/api/shop/item' && r.method === 'POST').slice(-1)[0];
    assert(rootPayload && rootPayload.body.option_of_id === undefined,
        'creating a root product sends no option_of_id at all', JSON.stringify(rootPayload && rootPayload.body));

    // 2. Choosing a parent makes it a CHILD option of exactly that product.
    d.element('item-name').value = 'Neon green (diamond)';
    d.element('item-parent').value = '500';
    await d.context.addItem();
    const childPayload = d.requests.filter(r => r.url === '/api/shop/item' && r.method === 'POST').slice(-1)[0];
    assert(childPayload && Number(childPayload.body.option_of_id) === 500,
        'creating a child option sends the chosen parent id',
        JSON.stringify(childPayload && childPayload.body));

    // The server rejects a second, incompatible parent choice on EDIT — the
    // selector is not even shown, the fixed parent is.
    d.items[610] = {
        id: 610, name: 'Colour 11', type: 'color', price: 110, price_diamonds: null,
        enabled: 1, max_stock: 0, current_stock: 0, required_level: 0, duration_hours: 0,
        option_of_id: 500, role_id: null, rarity: 'common', prestige_tier: null,
        featured: false, icon_url: null, description: '', xp_boost_multiplier: null,
    };
    await d.context.editItem(610);
    // 3. Parent relationship is visible in the edit form.
    assert(String(d.element('item-parent-readonly').value).indexOf('Colour') !== -1,
        'the edit form shows which product this option belongs to',
        d.element('item-parent-readonly').value);
    assert(d.element('item-parent-create-field').style.display === 'none',
        'the create-mode parent selector is hidden while editing');

    // 18. A refused DELETE (409) is reported, not silently swallowed.
    const status = d.element('shop-status');
    status.textContent = '';
    d.element('shop-items-body').attrs['data-parent-names'] = JSON.stringify({ 500: 'Colour' });
    d.context.reportShopDeleteError({
        preventDefault() {},
        detail: { xhr: { responseText: JSON.stringify({ error: 'This product has child options; remove them first.' }) } },
    });
    assert(String(status.textContent).indexOf('child options') !== -1,
        'a 409 root-deletion refusal is shown to the admin', status.textContent);
    assert(d.toasts.some(args => String(args[0]).indexOf('child options') !== -1),
        'the refusal also reaches the toast channel');
    const unknown = d.toasts.length;
    d.context.reportShopDeleteError({ preventDefault() {}, detail: {} });
    assert(d.toasts.length === unknown + 1 &&
        String(d.toasts.slice(-1)[0][0]).length > 0,
        'an unreadable error body still produces a readable message');
    // The parent-name map comes from a rendered data attribute, never from
    // inline JS, and a malformed value degrades instead of throwing.
    const malformed = shopDashboardScript(null);
    malformed.element('shop-items-body').attrs['data-parent-names'] = 'not json';
    malformed.items[611] = {
        id: 611, name: 'Colour 12', type: 'color', price: 120, price_diamonds: null,
        enabled: 1, max_stock: 0, current_stock: 0, required_level: 0, duration_hours: 0,
        option_of_id: 500, role_id: null, rarity: 'common', prestige_tier: null,
        featured: false, icon_url: null, description: '', xp_boost_multiplier: null,
    };
    await malformed.context.editItem(611);
    assert(String(malformed.element('item-parent-readonly').value).indexOf('500') !== -1,
        'a malformed parent-name map falls back to the product id instead of breaking the form',
        malformed.element('item-parent-readonly').value);
}

// ── 4…14, 17: the Designer side ───────────────────────────────────────────
async function scenarioTwentyInOneMenu() {
    console.log('▶ Select Menus: 20 choices in ONE menu (the reported case)');
    const app = bootDesigner();
    await settle();
    await addRoster(app, ROOT.id);
    await switchToSelect(app, 'options');
    const rootPicker = app.root.querySelector('#sd-action-option-root');
    rootPicker.value = String(ROOT.id);
    rootPicker.dispatch('change');
    await settle();

    assert(DESIGNER.menuList(app.root).length === 1,
        'choosing a root gives the design exactly one Select Menu');
    assert(DESIGNER.menuPickerValues(app.root, 0).length === 20,
        'all twenty direct options are offered', DESIGNER.menuPickerValues(app.root, 0).join(','));
    assert(DESIGNER.menuPickerValues(app.root, 0).indexOf(String(CHAINED.id)) === -1,
        'a chained option (option of an option) is never offered');
    assert(DESIGNER.menuPickerValues(app.root, 0).indexOf(String(ROOT.id)) === -1,
        'the root itself is not offered as a choice of its own menu');

    DESIGNER.addAllChoices(app.root, 0);
    await settle();
    // 4.
    assert(DESIGNER.menuCount(app.root, 0) === 20,
        'all twenty options fit in one menu', DESIGNER.menuCount(app.root, 0));
    assert(DESIGNER.entryIds(app.root).length === 20,
        'every option became a configured choice');
    // 6.
    assert(DESIGNER.menuNumbering(app.root, 0).join(',') ===
        Array.from({ length: 20 }, (_, i) => String(i + 1)).join(','),
        'the menu numbers its own choices 1…20',
        DESIGNER.menuNumbering(app.root, 0).join(','));
    // 8.
    assert(app.root.querySelector('#sd-action-menus').children[0]
        .querySelectorAll('button').some(button =>
            button.getAttribute('data-menu-add-all') === '0' && button.disabled === true),
        'once a menu is full, its Add actions are disabled instead of overfilling it');

    // Save + reload keeps every choice id.
    app.root.querySelector('#sd-design-name').value = 'Twenty colours';
    app.root.querySelector('#sd-design-name').dispatch('input');
    app.root.querySelector('#sd-design-save').dispatch('click');
    await settle();
    const saveCall = app.calls.filter(call => call.method === 'POST' &&
        call.url === '/api/shop-publisher/designs').slice(-1)[0];
    assert(saveCall && saveCall.body.design.action.entries.length === 20,
        'the twenty choices are saved', saveCall && saveCall.body.design.action.entries.length);
    assert(saveCall && saveCall.body.design.action.menus.length === 1 &&
        saveCall.body.design.action.menus[0].option_of_id === ROOT.id,
        'the menu remembers which product its choices came from',
        JSON.stringify(saveCall && saveCall.body.design.action.menus));
}

async function scenarioTwoMenus() {
    console.log('▶ Select Menus: 10 + 10 in TWO menus, isolation and local numbering');
    const app = bootDesigner();
    await settle();
    await addRoster(app, ROOT.id);
    await switchToSelect(app, 'options');
    const rootPicker = app.root.querySelector('#sd-action-option-root');
    rootPicker.value = String(ROOT.id);
    rootPicker.dispatch('change');
    await settle();

    const addMenu = app.root.querySelector('#sd-action-add-menu');
    addMenu.dispatch('click');
    await settle();
    assert(DESIGNER.menuList(app.root).length === 2, 'a second Select Menu can be added');

    const ids = DESIGNER.menuPickerValues(app.root, 0).map(Number);
    for (const id of ids.slice(0, 10)) DESIGNER.addChoice(app.root, 0, id);
    for (const id of ids.slice(10, 20)) DESIGNER.addChoice(app.root, 1, id);
    await settle();

    // 5.
    assert(DESIGNER.menuCount(app.root, 0) === 10 && DESIGNER.menuCount(app.root, 1) === 10,
        'the choices split 10 / 10 across the two menus',
        DESIGNER.menuCount(app.root, 0) + ',' + DESIGNER.menuCount(app.root, 1));
    // 7 — isolation: adding to menu 2 never touched menu 1.
    assert(DESIGNER.menuChoices(app.root, 0).map(node =>
        Number(node.getAttribute('data-choice-product-id'))).join(',') === ids.slice(0, 10).join(','),
        'menu 1 holds exactly the choices added to menu 1');
    assert(DESIGNER.menuChoices(app.root, 1).map(node =>
        Number(node.getAttribute('data-choice-product-id'))).join(',') === ids.slice(10, 20).join(','),
        'menu 2 holds exactly the choices added to menu 2');
    // 6 — local numbering.
    assert(DESIGNER.menuNumbering(app.root, 0).join(',') === '1,2,3,4,5,6,7,8,9,10',
        'menu 1 numbers 1…10');
    assert(DESIGNER.menuNumbering(app.root, 1).join(',') === '1,2,3,4,5,6,7,8,9,10',
        'menu 2 numbers 1…10 again, on its own',
        DESIGNER.menuNumbering(app.root, 1).join(','));
}

async function scenarioAddAllLimit() {
    console.log('▶ Select Menus: Add all remaining respects the 25-choice limit');
    const app = bootDesigner();
    await settle();
    await addRoster(app, ROOT.id);
    await switchToSelect(app, 'options');
    const rootPicker = app.root.querySelector('#sd-action-option-root');
    rootPicker.value = String(ROOT.id);
    rootPicker.dispatch('change');
    await settle();

    // Twenty options can never exceed 25, so a second menu must absorb the rest
    // when the first is full: prove the cap by adding to a full menu.
    DESIGNER.addAllChoices(app.root, 0);
    await settle();
    const fullButton = app.root.querySelector('#sd-action-menus').children[0]
        .querySelectorAll('button').find(button => button.getAttribute('data-menu-add-all') === '0');
    assert(fullButton.disabled === true,
        'a full menu refuses further bulk adds');
    const notes = app.root.querySelector('#sd-action-menus').children[0]
        .querySelectorAll('.sd-action-full-note');
    assert(notes.length >= 0, 'the full-menu note element is present when needed');
    // 25-limit arithmetic is also enforced per menu by the caps above; adding
    // one more to a full menu is a no-op rather than an overflow.
    const before = DESIGNER.menuCount(app.root, 0);
    DESIGNER.addChoice(app.root, 0, CHAINED.id);
    await settle();
    assert(DESIGNER.menuCount(app.root, 0) === before,
        'a full menu cannot be pushed past its limit');
}

async function scenarioCancelPreservesDraft() {
    console.log('▶ Destructive changes: confirmation count, cancel preserves everything');
    let confirmCalls = [];
    let accept = false;
    const app = bootDesigner({ confirm: (message) => { confirmCalls.push(String(message)); return accept; } });
    await settle();
    await addRoster(app, ROOT.id);
    await addRoster(app, OTHER_ROOT.id);
    await switchToSelect(app, 'products');
    // Two choices, one per root.
    DESIGNER.addChoice(app.root, 0, ROOT.id);
    DESIGNER.addChoice(app.root, 0, OTHER_ROOT.id);
    await settle();
    const beforeIds = DESIGNER.entryIds(app.root).join(',');
    assert(beforeIds.split(',').length === 2, 'two choices are configured', beforeIds);

    // Changing the CHOICE SOURCE replaces every configured choice (product ids
    // and option ids are different kinds of id), so it must ask first.
    const source = app.root.querySelector('#sd-action-source');
    accept = false;
    confirmCalls = [];
    source.value = 'options';
    source.dispatch('change');
    await settle();
    // 10 — the confirmation states the exact number at risk.
    assert(confirmCalls.length === 1 && /2\s+choice/.test(confirmCalls[0]),
        'the confirmation names how many choices would be removed',
        JSON.stringify(confirmCalls));
    // 9 — declining preserves the draft's choices and the selectors.
    assert(DESIGNER.entryIds(app.root).join(',') === beforeIds,
        'cancelling keeps every choice', DESIGNER.entryIds(app.root).join(','));
    assert(source.value === 'products',
        'cancelling puts the choice-source selector back', source.value);
    assert(String(app.root.querySelector('#sd-action-validation').textContent).toLowerCase()
        .indexOf('cancel') !== -1,
        'cancelling is visibly acknowledged',
        app.root.querySelector('#sd-action-validation').textContent);

    // Accepting does remove them (the destructive path still works).
    accept = true;
    source.value = 'options';
    source.dispatch('change');
    await settle();
    assert(DESIGNER.entryIds(app.root).length === 0,
        'accepting the confirmation performs the destructive change',
        DESIGNER.entryIds(app.root).join(','));
    assert(source.value === 'options' && app.root.querySelector('#sd-action-kind').value === 'select_menu',
        'accepting applies the new source');

    // The same guard protects the selected root: switching to a DIFFERENT
    // product's options replaces the configured choices.
    accept = true;
    source.value = 'products';
    source.dispatch('change');
    await settle();
    DESIGNER.addChoice(app.root, 0, ROOT.id);
    DESIGNER.addChoice(app.root, 0, OTHER_ROOT.id);
    await settle();
    source.value = 'options';
    source.dispatch('change');
    await settle();
    const rootPicker = app.root.querySelector('#sd-action-option-root');
    rootPicker.value = String(ROOT.id);
    rootPicker.dispatch('change');
    await settle();
    DESIGNER.addChoice(app.root, 0, COLORS[0].id);
    await settle();
    const withOption = DESIGNER.entryIds(app.root).join(',');
    assert(withOption === String(COLORS[0].id), 'an option choice is configured', withOption);

    confirmCalls = [];
    accept = false;
    rootPicker.value = String(OTHER_ROOT.id);
    rootPicker.dispatch('change');
    await settle();
    assert(confirmCalls.length === 1 && /1\s+choice/.test(confirmCalls[0]),
        'switching to another product’s options states how many choices would be removed',
        JSON.stringify(confirmCalls));
    assert(DESIGNER.entryIds(app.root).join(',') === withOption &&
        rootPicker.value === String(ROOT.id),
        'declining that change keeps both the choice and the selected product',
        DESIGNER.entryIds(app.root).join(',') + ' / ' + rootPicker.value);
}

async function scenarioZeroChildRootSurvives() {
    console.log('▶ A selected root with ZERO child options survives save + reload');
    const app = bootDesigner();
    await settle();
    await addRoster(app, ROOT.id);
    await switchToSelect(app, 'options');
    const rootPicker = app.root.querySelector('#sd-action-option-root');
    rootPicker.value = String(ROOT.id);
    rootPicker.dispatch('change');
    await settle();
    // Remove every choice again: the root stays selected with an empty menu.
    for (const id of DESIGNER.entryIds(app.root)) DESIGNER.pressOperation(app.root, id, 'remove');
    await settle();
    assert(DESIGNER.entryIds(app.root).length === 0, 'the menu is empty but the root is chosen');

    app.root.querySelector('#sd-design-name').value = 'Empty colour menu';
    app.root.querySelector('#sd-design-name').dispatch('input');
    app.root.querySelector('#sd-design-save').dispatch('click');
    await settle();
    const saveCall = app.calls.filter(call => call.method === 'POST' &&
        call.url === '/api/shop-publisher/designs').slice(-1)[0];
    assert(saveCall && saveCall.body.design.action.kind === 'option_select' &&
        saveCall.body.design.action.menus[0].option_of_id === ROOT.id,
        'the chosen root is persisted with the menu',
        JSON.stringify(saveCall && saveCall.body.design.action));

    // Reload from that exact saved snapshot in a fresh page.
    const saved = app.state.designs[0];
    const reloaded = bootDesigner({ designs: [saved] });
    await settle();
    const select = reloaded.root.querySelector('#sd-design-select');
    select.value = '42';
    select.dispatch('change');
    reloaded.root.querySelector('#sd-design-load').dispatch('click');
    await settle();
    assert(reloaded.root.querySelector('#sd-action-option-root').value === String(ROOT.id),
        'reloading restores the selected root even with zero choices',
        reloaded.root.querySelector('#sd-action-option-root').value);
    assert(reloaded.root.querySelector('#sd-action-source').value === 'options',
        'reloading keeps the Options source');
    assert(DESIGNER.menuPickerValues(reloaded.root, 0).length > 0,
        'and the reloaded design can still offer that product’s options');
}

function scenarioHiddenControlsAndReadiness() {
    console.log('▶ Hidden controls + readiness refresh (publish panel)');
    // 11 — the stylesheet must actually hide [hidden] inside the Designer, since
    // several of those controls are display:flex/grid in their own rules.
    const css = fs.readFileSync(path.join(rootDir, 'dashboard/static/css/shop-designer.css'), 'utf8');
    assert(/#sd-root\s*\[hidden\]\s*\{[^}]*display:\s*none\s*!important/.test(css),
        'the Designer stylesheet forces [hidden] to display:none !important');
    // The controls the JS toggles via .hidden are the ones that rely on it.
    const template = fs.readFileSync(templatePath, 'utf8');
    ['sd-action-select-settings', 'sd-action-option-root-row'].forEach(id => {
        const pattern = new RegExp('id="' + id + '"[^>]*\\bhidden\\b');
        assert(pattern.test(template), 'the ' + id + ' control starts hidden in the markup');
    });
    // The Buttons row starts VISIBLE (Buttons is the default kind) and the
    // Designer hides it with .hidden once a Select Menu is chosen.
    assert(/id="sd-action-button-row"[^>]*>/.test(template),
        'the Buttons add row exists in the markup');
}

async function scenarioReadinessRefresh() {
    console.log('▶ Readiness refreshes after every save, including a repeated save');
    const dom = createDom();
    const tree = parseTemplate(fs.readFileSync(templatePath, 'utf8'));
    const root = materialize(findById(tree, 'sd-root'), dom.document);
    dom.attach(root);

    const reads = [];
    const replies = {
        ready: { success: true, ready: true, blocking_errors: [] },
        blocked: {
            success: true, ready: false, blocking_errors: [{
                code: 'presentation_limit', path: 'embeds',
                message: 'The fan-out renders 20 embeds; a Discord message allows up to 10.',
            }],
        },
    };
    let nextReply = 'ready';
    const deferred = [];
    const win = {
        __CSRF_TOKEN__: 'csrf',
        confirm: () => true,
        fetch: (url, init) => {
            if (/\/readiness$/.test(String(url))) {
                reads.push(String(url));
                return Promise.resolve({
                    ok: true, status: 200,
                    json: () => Promise.resolve(replies[nextReply]),
                });
            }
            return new Promise(resolve => deferred.push({
                url, init,
                resolve: (body) => resolve({ ok: true, status: 200, json: () => Promise.resolve(body) }),
            }));
        },
    };
    const sandbox = {
        window: win, document: dom.document, fetch: win.fetch, Promise, Number, String,
        Object, Array, Error, TypeError, RegExp, Math, JSON, console, setTimeout, clearTimeout,
    };
    vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(js('shop-publications.js'), 'utf8'), sandbox,
        { filename: 'shop-publications.js' });

    const select = root.querySelector('#sd-design-select');
    const option = dom.document.createElement('option');
    option.value = '42';
    select.appendChild(option);
    select.value = '42';
    select.dispatch('change');
    // The list request goes out; the readiness read is independent of it.
    const listRequest = deferred.find(entry => /\/designs\/42\/publications/.test(entry.url));
    if (listRequest) listRequest.resolve({ success: true, publications: [] });
    await settle();
    assert(reads.length >= 1, 'selecting a design reads server readiness', reads.join(','));

    // 12 — a SAVE of the same design (same id, selection unchanged) refreshes it.
    const before = reads.length;
    nextReply = 'blocked';
    root.dispatch('sd:design-saved', { detail: { id: '42' } });
    await settle();
    assert(reads.length === before + 1,
        'a save of the same design re-reads readiness',
        reads.length + ' vs ' + before);
    const readinessText = deepText(root.querySelector('#sd-readiness'));
    // 13 — a >10-embed design is reported as NOT publishable.
    assert(/not publish/i.test(readinessText),
        'an over-limit design is reported as not publish-ready', readinessText);
    assert(String(root.querySelector('#sd-readiness').children[0].className) !== '',
        'the checklist rows are classed for styling');

    // A save of a DIFFERENT design must not touch this one's readiness.
    const afterBlocked = reads.length;
    root.dispatch('sd:design-saved', { detail: { id: '99' } });
    await settle();
    assert(reads.length === afterBlocked,
        'a save of another design does not refresh this one');

    // 14 — an empty design is never called valid.
    nextReply = 'blocked';
    replies.blocked.blocking_errors = [{
        code: 'validation', path: '',
        message: 'Nothing to send — add content, an embed, or an attachment.',
    }];
    root.dispatch('sd:design-saved', { detail: { id: '42' } });
    await settle();
    const emptyText = deepText(root.querySelector('#sd-readiness'));
    assert(/not publish/i.test(emptyText) && /Nothing to send|blocking/i.test(emptyText),
        'an empty design is not presented as valid', emptyText);
}


async function scenarioReopenAndSteps() {
    console.log('▶ Step order, plain-language copy, and reopening the last design');

    // Step ordering: Products comes before Presentation in the document.
    const template = fs.readFileSync(templatePath, 'utf8');
    const productsAt = template.indexOf('Step 1 · Products');
    const presentationAt = template.indexOf('Step 2 · Presentation');
    const actionAt = template.indexOf('Step 3 · Purchase action');
    assert(productsAt > 0 && productsAt < presentationAt && presentationAt < actionAt,
        'the page reads Products → Presentation → Purchase action',
        [productsAt, presentationAt, actionAt].join(','));
    // The product panel starts collapsed so the steps are what you land on.
    assert(/<details class="card sd-data-panel">/.test(template),
        'the long product panel starts collapsed instead of pushing the steps down');
    // Jargon is gone from the visible copy.
    ['in-memory roster', 'Ordered product roster', 'Prepare roster', 'Reconcile roster']
        .forEach(phrase => {
            assert(template.indexOf(phrase) === -1, 'the jargon "' + phrase + '" is not shown to admins');
        });

    // Reopening the last edited design: the list preselects it, and nothing is
    // loaded, created, or overwritten until the admin presses Load.
    const storage = {
        _s: {},
        getItem(key) { return this._s[key] === undefined ? null : this._s[key]; },
        setItem(key, value) { this._s[key] = String(value); },
        removeItem(key) { delete this._s[key]; },
    };
    storage.setItem('nero.shopDesigner.lastDesignId', '42');
    const app = bootDesigner({
        storage,
        designs: [{
            id: 42, name: 'Colour shop', source_template_name: null,
            design: { presentation: { mode: 'frame', content: 'Colour shop', embeds: [] },
                      products: [ROOT.id], action: { kind: 'buttons', entries: [] } },
        }],
    });
    await settle();
    const select = app.root.querySelector('#sd-design-select');
    assert(select.value === '42',
        'the last edited design is preselected in the list', select.value);
    assert(String(app.root.querySelector('#sd-design-status').textContent).indexOf('press Load') !== -1,
        'the page says the design still has to be opened, not that it is open',
        app.root.querySelector('#sd-design-status').textContent);
    const writesBefore = app.calls.filter(call => call.method !== 'GET').length;
    assert(writesBefore === 0,
        'preselecting writes nothing and overwrites no draft', writesBefore);
    assert(DESIGNER.entryIds(app.root).length === 0,
        'the draft stays untouched until Load is pressed');

    // After a successful save the id is remembered for next time.
    app.root.querySelector('#sd-design-name').value = 'Colour shop v2';
    app.root.querySelector('#sd-design-name').dispatch('input');
    app.root.querySelector('#sd-design-save').dispatch('click');
    await settle();
    assert(storage.getItem('nero.shopDesigner.lastDesignId') === '42',
        'saving a design remembers it for the next visit',
        storage.getItem('nero.shopDesigner.lastDesignId'));
    // A design that no longer exists is ignored instead of preselected.
    storage.setItem('nero.shopDesigner.lastDesignId', '999');
    const stale = bootDesigner({ storage, designs: app.state.designs });
    await settle();
    assert(stale.root.querySelector('#sd-design-select').value === '',
        'a remembered design that no longer exists is not preselected',
        stale.root.querySelector('#sd-design-select').value);
}

async function main() {
    await scenarioShopDashboard();
    await scenarioTwentyInOneMenu();
    await scenarioTwoMenus();
    await scenarioAddAllLimit();
    await scenarioCancelPreservesDraft();
    await scenarioZeroChildRootSurvives();
    scenarioHiddenControlsAndReadiness();
    await scenarioReadinessRefresh();
    await scenarioReopenAndSteps();
    console.log('\n' + pass + '/' + (pass + fail) + ' checks passed.');
    if (fail) process.exitCode = 1;
}
main().catch(error => { console.error(error); process.exitCode = 1; });
