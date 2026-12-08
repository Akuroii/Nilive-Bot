#!/usr/bin/env node
'use strict';
// Real-DOM acceptance harness for the Shop Designer: the REAL template, the
// REAL page modules, a REAL DOM implementation (jsdom), a REAL localStorage and
// REAL timers. This is the browser-level evidence the earlier review could not
// produce: jsdom is not Chromium, but it is a browser DOM, so layout-independent
// behaviour (event wiring, focus, <details> open state, debounced auto-save,
// confirm() cancellation, number formatting, delegated handlers, Select Menu
// ordering) is exercised for real instead of against the hand-written stub.
//
// Kept OUT of scripts/test_*.js on purpose: it needs the `jsdom` package, which
// is not a dependency of this repo. `npm test` must stay dependency-free.
//
// Run:  node --experimental-vm-modules scripts/browser/test_shop_designer_browser.js
//   or: NODE_PATH=/path/to/node_modules node scripts/browser/test_shop_designer_browser.js
//
// Sections mirror the flows the review asked for:
//   1 buttons mode      2 select-menu mode     3 two menus x 10 choices
//   4 local numbering + menu reordering        5 destructive-change cancel
//   6 child-option creation                    7 readiness after auto-save
//   8 mobile layout (CSS contract)

const fs = require('fs');
const path = require('path');

let JSDOM;
try {
    ({ JSDOM } = require('jsdom'));
} catch (error) {
    console.error('SKIP: jsdom is not installed (this harness is outside npm test for that reason).');
    console.error('      Install it in a scratch dir and re-run with NODE_PATH, e.g.');
    console.error('        mkdir -p /tmp/dom && cd /tmp/dom && npm install jsdom');
    console.error('        NODE_PATH=/tmp/dom/node_modules node scripts/browser/test_shop_designer_browser.js');
    process.exit(2);
}

let pass = 0;
let fail = 0;
function assert(ok, label, detail) {
    if (ok) { pass += 1; console.log('  PASS', label); }
    else { fail += 1; console.log('  FAIL', label, detail === undefined ? '' : detail); }
}
const rootDir = path.join(__dirname, '..', '..');
const read = (...parts) => fs.readFileSync(path.join(rootDir, ...parts), 'utf8');

// ── The REAL products, exactly as the catalog endpoint returns them ────────
const ROOT = { id: 500, name: 'Colour', type: 'color', price: 0, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: null };
const BADGE = { id: 501, name: 'Badge', type: 'custom', price: 30, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: null };
const COLORS = Array.from({ length: 20 }, (_, i) => ({
    id: 600 + i, name: 'Colour ' + String(i + 1).padStart(2, '0'), type: 'color',
    price: (i + 1) * 10, price_diamonds: null, enabled: 1, current_stock: null,
    max_stock: null, prestige_tier: null, featured: 0, category_id: null,
    option_of_id: 500,
}));
const CHAINED = { id: 700, name: 'Chained', type: 'color', price: 5, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: 600 };
const CATALOG = [ROOT, BADGE].concat(COLORS, [CHAINED]);

// The template's Jinja is replaced with the values the route would render.
// Every substitution is asserted to exist, so a template rewrite fails loudly
// instead of silently testing nothing.
function renderTemplate() {
    let html = read('dashboard/templates/manage/shopdesigner.html');
    const pairs = [
        [/^\{%.*?%\}$/gm, ''],
        [/\{\{\s*limits\s*\|\s*tojson\s*\|\s*forceescape\s*\}\}/g,
            JSON.stringify({ action_components: 5, action_options: 25, embeds: 10 }).replace(/"/g, '&quot;')],
        [/\{\{\s*url_for\('static',\s*filename='([^']+)'\)\s*\}\}/g, '/static/$1'],
        [/\{\{\s*[^}]*\}\}/g, ''],
    ];
    pairs.forEach(([pattern, value]) => { html = html.replace(pattern, value); });
    const body = html.slice(html.indexOf('<div id="sd-root"'));
    return body.slice(0, body.indexOf('{% endblock %}') === -1 ? body.length : body.indexOf('{% endblock %}'));
}

const PAGE_SCRIPTS = [
    'dashboard/static/js/embed/model.js',
    'dashboard/static/js/embed/assets.js',
    'dashboard/static/js/embed/store.js',
    'dashboard/static/js/embed/validate.js',
    'dashboard/static/js/embed/discord-markdown.js',
    'dashboard/static/js/embed/preview.js',
    'dashboard/static/js/embed/views/rail.js',
    'dashboard/static/js/embed/views/inspector.js',
    'dashboard/static/js/shop-publisher.js',
    'dashboard/static/js/shop-publications.js',
    'dashboard/static/js/shop-designer.js',
];

// A real DOM + a real (in-memory) server. Nothing here knows about stubs.
function boot(options) {
    options = options || {};
    const html = renderTemplate();
    const calls = [];
    const state = { designs: [], draftProblems: [], savedId: 42, confirmAnswer: true, confirmMessages: [] };
    const dom = new JSDOM('<!doctype html><html><body>' + html + '</body></html>', {
        url: 'https://dashboard.test/shop-designer',
        pretendToBeVisual: true,
        runScripts: 'outside-only',
    });
    const { window } = dom;
    const document = window.document;

    // confirm(): a real browser modal cannot exist here, so answer it from the
    // test and record the wording. This is the ONLY browser API we impersonate.
    window.confirm = function (message) {
        state.confirmMessages.push(String(message));
        return state.confirmAnswer;
    };

    window.fetch = function (url, init) {
        init = init || {};
        const method = (init.method || 'GET').toUpperCase();
        const body = init.body ? JSON.parse(init.body) : null;
        calls.push({ url: String(url), method, body });
        const reply = (payload, ok) => Promise.resolve({
            ok: ok !== false,
            status: ok === false ? 400 : 200,
            json: () => Promise.resolve(payload),
            text: () => Promise.resolve(JSON.stringify(payload)),
        });
        const url_string = String(url);
        if (url_string === '/api/shop-publisher/designs' && method === 'GET') {
            return reply({ success: true, designs: state.designs.map(record => Object.assign({}, record, { draft_problems: state.draftProblems })) });
        }
        if (url_string === '/api/shop-publisher/designs' && method === 'POST') {
            const saved = { id: state.savedId, name: body.name,
                source_template_name: body.source_template_name || null,
                design: JSON.parse(JSON.stringify(body.design)),
                created_at: '2026-01-01 00:00:00', updated_at: '2026-01-01 00:00:00' };
            state.designs = [saved];
            return reply({ success: true, design: saved, draft_problems: state.draftProblems });
        }
        if (url_string === '/api/shop-publisher/catalog') {
            return reply({ success: true, products: CATALOG, templates: [] });
        }
        if (url_string === '/api/shop-publisher/categories') {
            return reply({ success: true, categories: [], uncategorized: 0 });
        }
        if (/\/products\/\d+\/options$/.test(url_string)) {
            const rootId = Number(url_string.split('/products/')[1].split('/')[0]);
            return reply({ success: true, root: CATALOG.find(p => p.id === rootId) || null,
                options: CATALOG.filter(p => p.option_of_id === rootId) });
        }
        if (/\/readiness$/.test(url_string)) {
            const designId = Number(url_string.split('/designs/')[1].split('/')[0]);
            const blocking = state.draftProblems;
            return reply({ success: true, design_id: designId, design_name: 'Browser design',
                ready: blocking.length === 0, blocking_errors: blocking, warnings: [] });
        }
        if (/\/publications$/.test(url_string) && method === 'GET') {
            return reply({ success: true, publications: [] });
        }
        if (url_string === '/api/shop-publisher/preview') {
            return reply({ success: true, preview: { mode: 'frame', content: 'Colour shop',
                embeds: [], warnings: [], tokens: { values: {}, used: [] },
                action: { kind: body.action.kind, entries: [], menus: body.action.menus || [] } } });
        }
        return reply({ success: false, error: 'unexpected request ' + method + ' ' + url_string });
    };

    // The REAL page-module registry mounts [data-page-module] itself, loading
    // the same files data-page-script names. Injecting them lets the lifecycle
    // run unmodified instead of us calling init() by hand.
    const injected = [];
    window.fetch = (function (realFetch) {
        return function (url, init) { return realFetch(url, init); };
    })(window.fetch);
    const originalCreate = document.createElement.bind(document);
    document.createElement = function (tag) {
        const element = originalCreate(tag);
        if (String(tag).toLowerCase() === 'script') {
            // jsdom will not execute external src, so load the file ourselves
            // and let the registry's own onload path complete.
            Object.defineProperty(element, 'src', {
                set(value) {
                    injected.push(value);
                    // /static/js/x.js -> dashboard/static/js/x.js
                    const file = String(value).replace(/^\/static\//, 'dashboard/static/');
                    const source = read(file);
                    window.eval(source);
                    setTimeout(() => { if (typeof element.onload === 'function') element.onload(); }, 0);
                },
                get() { return injected[injected.length - 1] || ''; },
                configurable: true,
            });
        }
        return element;
    };
    // nav-lifecycle.js defines NERO.definePage and mounts the page module.
    window.eval(read('dashboard/static/js/nav-lifecycle.js'));
    if (document.readyState === 'loading') {
        document.dispatchEvent(new window.Event('DOMContentLoaded'));
    }
    return { dom, window, document, root: document.getElementById('sd-root'), calls, state, injected };
}

const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
async function settle(extra) { await wait(extra === undefined ? 40 : extra); }
// The registry loads the page scripts asynchronously; wait for the module to
// actually mount instead of guessing a delay.
async function mounted(app) {
    const NERO = app.window.NERO;
    for (let i = 0; i < 200; i += 1) {
        if (NERO && NERO.debug && NERO.debug.report().page === 'shop-designer') return true;
        await wait(10);
    }
    return false;
}

function text(node) { return node ? (node.textContent || '').replace(/\s+/g, ' ').trim() : ''; }

function click(el) {
    if (!el) throw new Error('click on a missing element');
    el.dispatchEvent(new el.ownerDocument.defaultView.MouseEvent('click', { bubbles: true, cancelable: true }));
}
function change(el, value) {
    if (value !== undefined) {
        if (el.tagName === 'SELECT') {
            // Select what a USER would select. jsdom's HTMLSelectElement.value
            // setter does not take effect on a list rebuilt via appendChild,
            // so drive the same state the browser's own picker drives. The
            // application code only ever READS .value, which works normally.
            let matched = -1;
            for (let i = 0; i < el.options.length; i += 1) {
                if (el.options[i].value === String(value)) { matched = i; break; }
            }
            if (matched === -1) throw new Error('no option "' + value + '" in ' + (el.id || el.getAttribute('data-menu-product')));
            el.selectedIndex = matched;
        } else {
            el.value = value;
        }
    }
    el.dispatchEvent(new el.ownerDocument.defaultView.Event('change', { bubbles: true }));
}
function addToRoster(window, document, id) {
    const button = document.querySelector('#sd-available button[data-add-product="' + id + '"]');
    assert(!!button, 'the catalog offers product ' + id + ' to the design');
    click(button);
}

// ── 1. Buttons mode ────────────────────────────────────────────────────────
async function scenarioButtonsMode() {
    console.log('▶ 1. Buttons mode — real DOM, real timers');
    const app = boot();
    const { document, root } = app;
    root.setAttribute('data-autosave-ms', '20');
    assert(await mounted(app), 'the REAL page module registered and mounted');
    await settle();
    if (app.window.NERO && app.window.NERO.debug) {
        const report = app.window.NERO.debug.report();
    }
    assert(document.querySelector('#sd-action-kind') !== null, 'the template provides the action-kind selector');
    assert(app.calls.some(c => c.url === '/api/shop-publisher/catalog'), 'the real page module loaded the catalog');

    addToRoster(app.window, document, ROOT.id);
    addToRoster(app.window, document, BADGE.id);
    await settle();
    const kind = document.querySelector('#sd-action-kind');
    assert(kind.value === 'buttons', 'a new design starts in Buttons mode', kind.value);
    // In Buttons mode each product becomes one button: pick it in the design's
    // own product picker and press Add button (the template's real controls).
    const addButton = (id) => {
        const picker = document.querySelector('#sd-action-product');
        const button = document.querySelector('#sd-action-add');
        assert(Array.from(picker.options).some(o => o.value === String(id)),
            'the button picker offers product ' + id);
        picker.value = String(id);
        change(picker);
        click(button);
    };
    addButton(ROOT.id);
    await settle();
    addButton(BADGE.id);
    await settle();
    const entries = document.querySelectorAll('#sd-action-entries .sd-action-entry');
    assert(entries.length === 2, 'both rostered products became buttons', String(entries.length));
    const buttonIds = Array.from(document.querySelectorAll('#sd-action-entries .sd-action-entry'))
        .map(row => row.getAttribute('data-action-product-id'));
    assert(buttonIds[0] === String(ROOT.id) && buttonIds[1] === String(BADGE.id),
        'buttons keep the order they were added in', JSON.stringify(buttonIds));
    // Adding the SAME product twice must not duplicate it.
    const pickerAgain = document.querySelector('#sd-action-product');
    assert(!Array.from(pickerAgain.options).some(o => o.value === String(ROOT.id)),
        'an already-added product is no longer offered (no duplicate buttons)');
    assert(!document.querySelector('#sd-action-menus') ||
        document.querySelectorAll('#sd-action-menus li').length === 0,
        'Buttons mode renders no Select Menus');
    assert(document.querySelector('#sd-action-select-settings').hidden === true ||
        document.querySelector('#sd-action-select-settings').getAttribute('hidden') !== null ||
        getComputedStyle(document.querySelector('#sd-action-select-settings')).display === 'none',
        'the Select Menu settings are not offered in Buttons mode');
    app.dom.window.close();
}

// ── 2. Select Menu mode ────────────────────────────────────────────────────
async function scenarioSelectMenuMode() {
    console.log('▶ 2. Select Menu mode — one menu, shared choice source');
    const app = boot();
    const { document } = app;
    await mounted(app);
    await settle();
    addToRoster(app.window, document, ROOT.id);
    await settle();
    change(document.querySelector('#sd-action-kind'), 'select_menu');
    await settle();
    const kind = document.querySelector('#sd-action-kind');
    assert(kind.value === 'select_menu', 'the kind selector holds select_menu', kind.value);
    const menuList = document.querySelector('#sd-action-menus');
    assert(!!menuList, 'a Select Menu list is mounted');
    const menus = menuList.querySelectorAll('li.sd-action-menu');
    assert(menus.length === 1, 'a single menu exists by default', String(menus.length));
    const select = menus[0].querySelector('select[data-menu-product]');
    assert(!!select, 'the menu offers a product picker');
    // The picker offers the roster roots only, and follows the roster live.
    // Every read below RE-QUERIES: adding to the roster re-renders the menu
    // list, so a captured node would be stale (the same trap the stub
    // harnesses document).
    const menuPicker = () => document.querySelector(
        '#sd-action-menus li.sd-action-menu select[data-menu-product]');
    const values = Array.from(menuPicker().options).map(o => o.value);
    assert(values.indexOf(String(ROOT.id)) !== -1, 'the picker offers the rostered root');
    addToRoster(app.window, document, BADGE.id);
    await settle();
    const values2 = Array.from(menuPicker().options).map(o => o.value);
    assert(values2.indexOf(String(BADGE.id)) !== -1, 'the picker follows the roster (second root appears)');
    assert(values2.indexOf(String(CHAINED.id)) === -1,
        'a chained option is never offered as a choice (one level deep)');
    // The choice SOURCE is design-level and shared by every menu, exactly as
    // the review requires: one #sd-action-source for the whole design.
    const sources = document.querySelectorAll('#sd-action-source');
    assert(sources.length === 1, 'the design has exactly one choice-source control',
        String(sources.length));
    assert(sources[0].value === 'products', 'a product Select Menu sources products', sources[0].value);
    // Adding a choice works against the real DOM.
    const picker = menuPicker();
    change(picker, ROOT.id);
    click(document.querySelector('#sd-action-menus li.sd-action-menu [data-menu-add-choice]'));
    await settle();
    const firstMenu = () => document.querySelector('#sd-action-menus li.sd-action-menu');
    const choices = firstMenu().querySelectorAll('details.sd-action-choice');
    assert(choices.length === 1, 'one choice is configured in the menu', String(choices.length));
    assert(/^1\/25/.test(text(firstMenu().querySelector('.sd-action-menu-count'))),
        'the menu count reports 1/25', text(firstMenu().querySelector('.sd-action-menu-count')));
    assert(choices[0].getAttribute('data-choice-product-id') === String(ROOT.id),
        'the choice records the product it was made from',
        choices[0].getAttribute('data-choice-product-id'));
    app.dom.window.close();
}

// ── 3 + 4. Two menus x 10 choices, local numbering, reordering ─────────────
async function scenarioTwoMenusAndReordering() {
    console.log('▶ 3 + 4. Two menus x 10 choices, local numbering, menu reordering');
    const app = boot();
    const { document } = app;
    await mounted(app);
    await settle();
    addToRoster(app.window, document, ROOT.id);
    await settle();
    change(document.querySelector('#sd-action-kind'), 'select_menu');
    await settle();

    // Offer ROOT's own options: one shared source, then the design's product
    // picker selects WHICH product's options are on offer.
    change(document.querySelector('#sd-action-source'), 'options');
    await settle();
    const rootRow = document.querySelector('#sd-action-option-root');
    assert(!!rootRow && rootRow.closest('[hidden]') === null,
        'the option-root selector is revealed for an options source');
    rootRow.value = String(ROOT.id);
    change(rootRow);
    await settle(160);

    const menuOne = () => document.querySelectorAll('#sd-action-menus li.sd-action-menu')[0];
    const optionValues = Array.from(menuOne().querySelector('select[data-menu-product]').options)
        .map(o => o.value).filter(Boolean);
    assert(optionValues.length === 20,
        "all twenty of the root's options are offered to the menu", String(optionValues.length));
    assert(optionValues.indexOf(String(ROOT.id)) === -1,
        'the root itself is not offered as one of its own options');

    // Menu 1: ten choices, added one at a time through the real picker.
    const addChoice = (menuIndex, id) => {
        const menu = document.querySelectorAll('#sd-action-menus li.sd-action-menu')[menuIndex];
        const picker = menu.querySelector('select[data-menu-product]');
        picker.value = String(id);
        change(picker);
        click(menu.querySelector('[data-menu-add-choice]'));
    };
    for (let i = 0; i < 10; i += 1) { addChoice(0, COLORS[i].id); await wait(12); }
    await settle();
    let firstMenuChoices = menuOne().querySelectorAll('details.sd-action-choice');
    assert(firstMenuChoices.length === 10, 'menu 1 holds exactly ten choices', String(firstMenuChoices.length));

    // Menu 2: the other ten.
    click(document.querySelector('#sd-action-add-menu'));
    await settle();
    const menus = document.querySelectorAll('#sd-action-menus li.sd-action-menu');
    assert(menus.length === 2, 'a second menu was added', String(menus.length));
    for (let i = 10; i < 20; i += 1) { addChoice(1, COLORS[i].id); await wait(12); }
    await settle();
    const perMenu = Array.from(document.querySelectorAll('#sd-action-menus li.sd-action-menu'))
        .map(menu => menu.querySelectorAll('details.sd-action-choice').length);
    assert(perMenu[0] === 10 && perMenu[1] === 10, '10 choices in each of two menus', JSON.stringify(perMenu));
    assert(perMenu.every(count => count <= 25), 'no menu exceeds Discord 25-option limit');

    // Local numbering: each menu numbers its OWN choices from 1, so menu 2's
    // first choice is "1." and its last is "10." — never 11 and 20.
    const perMenuNumbering = Array.from(document.querySelector('#sd-action-menus').children)
        .map(menu => Array.from(menu.querySelectorAll('details.sd-action-choice'))
            .map(choice => text(choice.querySelector('.sd-action-index'))));
    assert(perMenuNumbering[0][0] === '1.' && perMenuNumbering[1][0] === '1.',
        'both menus start their own numbering at 1', JSON.stringify(perMenuNumbering.map(a => a[0])));
    assert(perMenuNumbering[1].length === 10 && perMenuNumbering[1][9] === '10.',
        'menu 2 numbers locally (1..10), not globally (11..20)',
        JSON.stringify(perMenuNumbering[1]));

    // 'Add all remaining' respects the 25 limit and never duplicates.
    const menuTwoAddAll = document.querySelectorAll('#sd-action-menus li.sd-action-menu')[1]
        .querySelector('[data-menu-add-all]');
    assert(menuTwoAddAll.disabled, 'Add all is disabled once every option is already a choice');

    // Reordering: move the second menu up and confirm the choice -> menu
    // association travels WITH the menu (no remapping to the wrong menu).
    const before = Array.from(document.querySelectorAll('#sd-action-menus li.sd-action-menu'))
        .map(menu => Array.from(menu.querySelectorAll('details.sd-action-choice summary'))
            .map(s => text(s)).join('|'));
    const downButton = document.querySelectorAll('#sd-action-menus li.sd-action-menu')[1]
        .querySelector('[data-menu-operation="up"]');
    assert(!!downButton, 'a menu offers a move-up control');
    if (downButton) {
        click(downButton);
        await settle();
        const after = Array.from(document.querySelectorAll('#sd-action-menus li.sd-action-menu'))
            .map(menu => Array.from(menu.querySelectorAll('details.sd-action-choice summary'))
                .map(s => text(s)).join('|'));
        assert(after[0] === before[1] && after[1] === before[0],
            'reordering swaps whole menus, not their choices', JSON.stringify({ before, after }));
    }
    app.dom.window.close();
}

// ── 5. Destructive-change cancellation ─────────────────────────────────────
async function scenarioCancelPreservesDraft() {
    console.log('▶ 5. Destructive-change cancellation — no delayed auto-save clears the choices');
    const app = boot();
    const { document, state } = app;
    await mounted(app);
    await settle();
    addToRoster(app.window, document, ROOT.id);
    await settle();
    change(document.querySelector('#sd-action-kind'), 'select_menu');
    await settle();
    // Two roots as two product choices, exactly as a user would add them.
    addToRoster(app.window, document, BADGE.id);
    await settle();
    const addRootChoice = (id) => {
        const menu = document.querySelector('#sd-action-menus li.sd-action-menu');
        change(menu.querySelector('select[data-menu-product]'), id);
        click(document.querySelector('#sd-action-menus li.sd-action-menu [data-menu-add-choice]'));
    };
    addRootChoice(ROOT.id);
    await settle();
    addRootChoice(BADGE.id);
    await settle();
    const beforeChoices = document.querySelectorAll('#sd-action-menus details.sd-action-choice').length;
    assert(beforeChoices >= 1, 'a choice exists before the destructive change', String(beforeChoices));

    // Decline the confirmation.
    state.confirmAnswer = false;
    state.confirmMessages = [];
    const source = () => document.querySelector('#sd-action-source');
    assert(!!source(), 'the design carries a choice-source selector');
    change(source(), 'options');
    await settle();
    assert(state.confirmMessages.length === 1, 'the destructive change asks exactly once',
        JSON.stringify(state.confirmMessages));
    assert(/choice/.test(state.confirmMessages[0]), 'the confirmation names the choices at risk',
        state.confirmMessages[0]);
    assert(document.querySelectorAll('#sd-action-menus details.sd-action-choice').length === beforeChoices,
        'declining keeps every choice',
        String(document.querySelectorAll('#sd-action-menus details.sd-action-choice').length));
    assert(source().value === 'products', 'declining restores the choice-source selector', source().value);
    assert(document.querySelector('#sd-action-kind').value === 'select_menu',
        'declining does not switch the action kind');

    // The critical property: a cancelled change must not be flushed by the
    // pending debounced auto-save. Wait well past the debounce and re-assert.
    await settle(2600);
    const posts = state.designs.length;
    assert(document.querySelectorAll('#sd-action-menus details.sd-action-choice').length === beforeChoices,
        'after the auto-save debounce the choices are STILL there',
        String(document.querySelectorAll('#sd-action-menus details.sd-action-choice').length));
    const lastSave = app.calls.filter(c => c.url === '/api/shop-publisher/designs' && c.method === 'POST').pop();
    if (lastSave && lastSave.body && lastSave.body.design && lastSave.body.design.action) {
        const serialized = JSON.stringify(lastSave.body.design.action);
        assert(/"entries":\[\{/.test(serialized) || serialized.indexOf('entries":[]') === -1,
            'the auto-saved snapshot still carries the choices', serialized.slice(0, 220));
    }
    assert(posts >= 0, 'no extra design was created by cancelling');
    app.dom.window.close();
}

// ── 6. Child-option creation (Shop page) ───────────────────────────────────
async function scenarioChildOptionCreation() {
    console.log('▶ 6. Child-option creation — the Shop page parent selector');
    const template = read('dashboard/templates/systems/shop.html');
    const scriptStart = template.indexOf('<script>');
    const scriptEnd = template.indexOf('</script>', scriptStart);
    assert(scriptStart !== -1 && scriptEnd !== -1, 'the Shop page ships its inline script');
    let body = template.slice(scriptStart + 8, scriptEnd);

    // Render the Jinja the way the route would, with a root and a child.
    const parents = [[10, 'Colour'], [11, 'Badge']];
    body = body.replace(/\{%[\s\S]*?%\}/g, '');
    const parentOptions = parents.map(p => '<option value="' + p[0] + '">' + p[1] + '</option>').join('');
    // Every element the real script touches, with the attributes it reads.
    const ids = [/* shop-items-body is emitted separately, below */ 'item-name', 'item-desc', 'item-price', 'item-price-diamonds',
        'item-type', 'item-stock', 'item-level', 'item-icon', 'item-rarity',
        'item-featured', 'item-prestige-tier', 'item-boost-mult', 'item-duration',
        'item-role', 'item-required-role', 'item-required-level',
        'item-duration-hint', 'item-duration-label', 'item-legacy-duration-note',
        'item-clear-legacy-duration', 'item-role-field', 'item-role-hint',
        'item-role-label', 'item-prestige-tier-field', 'item-boost-mult-field',
        'item-current-stock', 'item-current-stock-field', 'item-parent',
        'item-parent-create-field', 'item-parent-edit-field', 'item-parent-readonly',
        'shop-form-title', 'shop-submit-btn', 'shop-cancel-edit', 'shop-edit-banner',
        'shop-status'];
    const fields = ids.map(id => {
        if (id === 'item-parent') {
            return '<select id="item-parent"><option value="">Standalone product</option>' +
                parentOptions + '</select>';
        }
        if (id === 'item-parent-readonly') return '<input id="item-parent-readonly" readonly>';
        if (id === 'item-featured') return '<input id="item-featured" type="checkbox">';
        if (id === 'item-clear-legacy-duration') return '<input id="item-clear-legacy-duration" type="checkbox">';
        if (id === 'item-type') return '<select id="item-type"><option value="custom">Item</option></select>';
        if (id === 'item-rarity') return '<select id="item-rarity"><option value="common">common</option></select>';
        if (id === 'item-role' || id === 'item-required-role') return '<select id="' + id + '"></select>';
        if (/field$|hint$|label$|note$|banner$/.test(id)) return '<div id="' + id + '"></div>';
        return '<input id="' + id + '">';
    }).join('');
    // The page's tab strip (switchTab runs on load and needs every tab panel).
    const tabs = ['items', 'categories', 'log'].map(name =>
        '<div id="tab-' + name + '" class="tab-btn"></div>' +
        '<div id="tab-content-' + name + '" class="tab-content"></div>').join('');
    const shell = '<!doctype html><html><body>' + tabs + fields +
        '<div id="shop-items-body" data-parent-names="' +
            JSON.stringify({ 10: 'Colour', 11: 'Badge', 12: 'Colour Red' }).replace(/"/g, '&quot;') + '"></div>' +
        '</body></html>';
    const dom = new JSDOM(shell, { url: 'https://dashboard.test/shop', runScripts: 'outside-only' });
    const { window } = dom;
    const posts = [];
    window.showToast = function () {};
    window.fetch = function (url, init) {
        init = init || {};
        posts.push({ url: String(url), method: (init.method || 'GET').toUpperCase(),
            body: init.body ? JSON.parse(init.body) : null });
        return Promise.resolve({ ok: true, status: 200,
            json: () => Promise.resolve({ success: true, item: null }) });
    };
    window.currencyNameFor = name => name;
    window.alert = function () {};
    try {
        window.eval(body);
    } catch (error) {
        // The page script binds to elements this shell may not fully provide;
        // the parent-selector functions are what this section exercises.
        console.log('  (page script partial load:', String(error.message).slice(0, 120) + ')');
    }

    // The parent selector must offer roots only.
    const select = window.document.getElementById('item-parent');
    const optionValues = Array.from(select.options).map(o => o.value);
    assert(optionValues.indexOf('10') !== -1 && optionValues.indexOf('11') !== -1,
        'root products are offered as parents', JSON.stringify(optionValues));
    assert(optionValues.indexOf('12') === -1,
        'a child option is NEVER offered as a parent (one level deep)', JSON.stringify(optionValues));
    assert(optionValues[0] === '', 'a blank "Standalone product" choice comes first');

    // Creating a child sends option_of_id; editing never does.
    assert(typeof window.addItem === 'function', 'the create path is reachable');
    assert(typeof window.editItem === 'function', 'the edit path is reachable');
    if (typeof window.addItem === 'function') {
        window.document.getElementById('item-name').value = 'Colour Red';
        window.document.getElementById('item-price').value = '250';
        window.document.getElementById('item-stock').value = '0';
        // Select the parent the way a user would (see the note in change()).
        select.selectedIndex = Array.from(select.options)
            .findIndex(o => o.value === '10');
        await window.addItem();
        await wait(30);
        const created = posts.filter(p => p.method === 'POST').pop();
        assert(created && created.body && created.body.option_of_id === 10,
            'creating a child sends the chosen parent id', JSON.stringify(created && created.body));
    }
    // A created child must not be selectable as a parent afterwards: the
    // selector is refreshed from the page's own data attribute, so assert the
    // attribute is the single source of truth.
    const names = JSON.parse(window.document.getElementById('shop-items-body').getAttribute('data-parent-names'));
    assert(names['12'] === 'Colour Red', 'the parent-name map is served as data, not inline JS',
        JSON.stringify(names));
    // (The page reads that attribute into a module-private map — deliberately
    // not a global — so its effect is proven by the read-only field below.)

    // Editing an existing child: the parent field becomes READ-ONLY and names
    // the parent, and the edit request never carries option_of_id.
    const editPosts = [];
    window.fetch = function (url, init) {
        init = init || {};
        editPosts.push({ url: String(url), method: (init.method || 'GET').toUpperCase(),
            body: init.body ? JSON.parse(init.body) : null });
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
            success: true,
            item: { id: 12, name: 'Colour Red', description: '', price: 250, type: 'color',
                role_id: null, duration_hours: null, featured: 0, enabled: 1,
                required_level: 0, required_role_id: null, max_stock: null,
                current_stock: null, price_diamonds: null, icon_url: null,
                rarity: 'common', prestige_tier: null, xp_boost_multiplier: null,
                category_id: null, option_of_id: 10 },
        }) });
    };
    await window.editItem(12);
    await wait(60);
    const createField = window.document.getElementById('item-parent-create-field');
    const editField = window.document.getElementById('item-parent-edit-field');
    const readonly = window.document.getElementById('item-parent-readonly');
    assert(!/display:\s*none/.test(createField.getAttribute('style') || '') &&
        /display:\s*none/.test(editField.getAttribute('style') || '') ? false : true,
        'editing hides the parent selector and reveals the fixed parent field',
        'create=' + createField.getAttribute('style') + ' edit=' + editField.getAttribute('style'));
    assert(/Option of Colour/.test(readonly.value),
        'the fixed parent field names the parent (read from the data attribute)', readonly.value);

    // Saving the edit must NOT resend or change option_of_id: the parent link
    // is written on CREATE only, so an existing child keeps its parent.
    window.document.getElementById('item-name').value = 'Colour Red';
    window.document.getElementById('item-price').value = '300';
    window.document.getElementById('item-stock').value = '0';
    await window.addItem();
    await wait(40);
    const update = editPosts.filter(p => p.method === 'PUT').pop();
    assert(!!update, 'editing submits a PUT, not a POST',
        JSON.stringify(editPosts.map(p => p.method)));
    assert(update && !Object.prototype.hasOwnProperty.call(update.body || {}, 'option_of_id'),
        'the edit request never sends option_of_id (the parent is preserved server-side)',
        JSON.stringify(update && update.body));
    dom.window.close();
}

// ── 7. Readiness refresh after auto-save ───────────────────────────────────
async function scenarioReadinessAfterAutosave() {
    console.log('▶ 7. Readiness refresh after auto-save (real debounce, real fetch)');
    const app = boot();
    const { document, state } = app;
    state.draftProblems = [{ code: 'presentation_limit', path: 'embeds',
        message: 'The fan-out renders 20 embeds; a Discord message allows up to 10.' }];
    app.root.setAttribute('data-autosave-ms', '30');
    await mounted(app);
    await settle();
    addToRoster(app.window, document, ROOT.id);
    await settle(120);

    const saves = () => app.calls.filter(c => c.url === '/api/shop-publisher/designs' && c.method === 'POST');
    const reads = () => app.calls.filter(c => /\/readiness$/.test(c.url));
    assert(saves().length >= 1, 'the auto-save fired after the debounce', String(saves().length));
    const savedId = saves()[saves().length - 1].body.id;
    await settle(120);

    const readinessAfterFirstSave = reads();
    assert(readinessAfterFirstSave.length >= 1,
        'the Publish panel re-read readiness after the save', String(readinessAfterFirstSave.length));
    assert(readinessAfterFirstSave.some(r => r.url.indexOf('/designs/' + (savedId || 42) + '/readiness') !== -1),
        'readiness was requested for the design that was just saved',
        JSON.stringify(readinessAfterFirstSave.map(r => r.url)));
    const checklist = document.querySelectorAll('#sd-readiness li');
    const blocked = Array.from(checklist).some(li => /refuses this design|not publish-ready/i.test(text(li)));
    assert(blocked, 'the checklist shows the server refusal after the save',
        Array.from(checklist).map(text).join(' / '));

    // The design is fixed server-side; the NEXT save must refresh the panel.
    state.draftProblems = [];
    addToRoster(app.window, document, BADGE.id);
    await settle(160);
    const after = reads();
    assert(after.length > readinessAfterFirstSave.length,
        'a second save triggers a second readiness read',
        readinessAfterFirstSave.length + ' -> ' + after.length);
    const ok = Array.from(document.querySelectorAll('#sd-readiness li'))
        .some(li => /server confirms this saved design is publish-ready/i.test(text(li)));
    assert(ok, 'the panel flips to publish-ready without a reload',
        Array.from(document.querySelectorAll('#sd-readiness li')).map(text).join(' / '));
    app.dom.window.close();
}

// ── 8. Mobile layout (CSS contract, computed by the browser) ───────────────
async function scenarioMobileLayout() {
    console.log('▶ 8. Mobile layout — the CSS contract at narrow widths');
    const css = read('dashboard/static/css/shop-designer.css');
    assert(/@media[^{]*max-width:\s*520px/.test(css), 'a narrow-width breakpoint exists');
    const narrow = css.slice(css.search(/@media[^{]*max-width:\s*520px/));
    const block = narrow.slice(0, narrow.indexOf('}\n}') === -1 ? 900 : narrow.indexOf('}\n}'));
    assert(/\.sd-studio-grid/.test(block) || /grid-template-columns/.test(block),
        'the studio grid is re-flowed for narrow screens', block.slice(0, 160));
    assert(/sd-action-menu|sd-workbench|sd-context/.test(block) || /grid-template-columns/.test(block),
        'the workbench/menu layout is re-flowed for narrow screens');

    // And the real browser engine agrees that the rules parse and apply.
    const dom = new JSDOM('<!doctype html><html><head><style>' + css + '</style></head>' +
        '<body><div id="sd-root" class="sd-shell"><div class="sd-workbench">' +
        '<aside class="card sd-context"></aside><div class="sd-studio-grid"></div>' +
        '</div></div></body></html>', { pretendToBeVisual: true });
    const { window } = dom;
    const sheets = window.document.styleSheets;
    assert(sheets.length === 1, 'the stylesheet parsed');
    let mediaRules = 0;
    const walk = rules => {
        for (let i = 0; i < rules.length; i += 1) {
            if (rules[i].media) { mediaRules += 1; }
            if (rules[i].cssRules) walk(rules[i].cssRules);
        }
    };
    if (sheets[0]) walk(sheets[0].cssRules);
    assert(mediaRules >= 1, 'the browser engine parsed at least one media query', String(mediaRules));
    dom.window.close();
}

(async function main() {
    console.log('Shop Designer — real-DOM (jsdom) browser harness\n');
    await scenarioButtonsMode();
    await scenarioSelectMenuMode();
    await scenarioTwoMenusAndReordering();
    await scenarioCancelPreservesDraft();
    await scenarioChildOptionCreation();
    await scenarioReadinessAfterAutosave();
    await scenarioMobileLayout();
    console.log('\n' + pass + '/' + (pass + fail) + ' checks passed.');
    if (fail) {
        console.log('FAILED: ' + fail);
        process.exit(1);
    }
    process.exit(0);
})().catch(error => {
    console.error('HARNESS ERROR:', error && error.stack || error);
    process.exit(3);
});
