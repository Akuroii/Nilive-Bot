#!/usr/bin/env node
'use strict';
// Shop Designer contract: legacy single-list restore, arbitrary Select Menu
// counts/order/assignment, preview parity, save/reload, removal, and Discord's
// actual five-row cap. All API routes are mocked; no purchase is executed.
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { createDom, parseTemplate, findById, materialize } = require('./support/dom_stub.js');

let pass = 0, fail = 0;
function assert(ok, label, detail) {
    if (ok) { pass += 1; console.log('  PASS', label); }
    else { fail += 1; console.log('  FAIL', label, detail || ''); }
}
function deepText(node) {
    if (!node) return '';
    if (node.nodeType === 3) return node.nodeValue || '';
    return (node._text || '') + ' ' + (node._html || '') + ' ' + (node.children || []).map(deepText).join(' ');
}
async function tick() { await new Promise(resolve => setTimeout(resolve, 0)); }
async function settle() { for (let i = 0; i < 5; i += 1) await tick(); }
// M2 (D5): validation is automatic only — wait past the 400ms debounce.
async function autoCheck() { await new Promise(resolve => setTimeout(resolve, 480)); await tick(); await tick(); }

const rootDir = path.join(__dirname, '..');
const js = (...parts) => path.join(rootDir, 'dashboard', 'static', 'js', ...parts);
const COLORS = Array.from({ length: 125 }, (_, index) => ({
    id: 2001 + index,
    name: 'Color ' + String(index + 1).padStart(2, '0'),
    type: 'color',
    price: (index + 1) * 100,
    price_diamonds: null,
    enabled: 1,
    current_stock: null,
    max_stock: null,
    prestige_tier: null,
    featured: 0,
    category_id: null,
    option_of_id: null,
}));

async function main() {
    let dom = createDom();
    const pages = {};
    const window = {
        NERO: { definePage(name, module) { pages[name] = module; } },
        __BOT_IDENTITY__: { name: 'Test Bot', avatar: null },
    };
    const sandbox = {
        window, document: dom.document, console, setTimeout, clearTimeout, Promise,
        Object, Array, Math, Date, JSON, Number, String, RegExp, Error, TypeError,
        Set, Map, Symbol, isFinite, parseInt,
    };
    vm.createContext(sandbox);
    [
        js('embed/model.js'), js('embed/assets.js'), js('embed/store.js'), js('embed/validate.js'),
        js('embed/discord-markdown.js'), js('embed/preview.js'), js('embed/views/rail.js'),
        js('embed/views/inspector.js'), js('shop-publisher.js'), js('shop-designer.js'),
    ].forEach(file => vm.runInContext(fs.readFileSync(file, 'utf8'), sandbox, { filename: path.basename(file) }));

    function newRoot(document) {
        const template = parseTemplate(fs.readFileSync(path.join(rootDir, 'dashboard/templates/manage/shopdesigner.html'), 'utf8'));
        const nextRoot = materialize(findById(template, 'sd-root'), document.document);
        document.attach(nextRoot);
        return nextRoot;
    }
    function legacyRecord() {
        return {
            id: 42,
            name: 'Legacy single color menu',
            source_template_name: null,
            design: {
                presentation: { mode: 'frame', content: 'Choose a color', embeds: [] },
                products: COLORS.map(color => color.id),
                action: {
                    kind: 'product_select',
                    placeholder: 'Choose one of the first colors',
                    entries: COLORS.slice(0, 10).map((color, index) => ({
                        product_id: color.id,
                        label: 'Legacy label ' + String(index + 1).padStart(2, '0'),
                        description: 'Legacy price ' + (index + 1),
                        emoji: '🎨',
                    })),
                },
            },
        };
    }
    let savedRecord = legacyRecord();
    const originalCatalog = JSON.stringify(COLORS);
    let root = newRoot(dom);
    const calls = [];

    function previewFor(body) {
        const menuConfigs = Array.isArray(body.action.menus) && body.action.menus.length
            ? body.action.menus : null;
        const groups = menuConfigs ? menuConfigs.map(() => []) : null;
        const entries = body.action.entries.map(entry => {
            const product = COLORS.find(color => color.id === entry.product_id);
            const built = {
                product_id: entry.product_id,
                custom_id: 'shop_buy_' + entry.product_id,
                label: entry.label || product.name,
                description: entry.description || 'Price ' + product.price,
                emoji: entry.emoji || '',
                free: false,
            };
            if (menuConfigs) {
                built.menu_index = Number(entry.menu_index);
                groups[built.menu_index].push(built);
            }
            return built;
        });
        const action = { kind: body.action.kind, entries };
        if (menuConfigs) {
            action.menus = menuConfigs.map((menu, index) => ({
                component_custom_id: 'shop_buy_sel_42_' + index,
                placeholder: menu.placeholder,
                entries: groups[index],
            }));
            action.component_custom_id = action.menus[0].component_custom_id;
            action.placeholder = action.menus[0].placeholder;
        } else {
            action.component_custom_id = 'shop_buy_sel_42';
            action.placeholder = body.action.placeholder || 'Select…';
        }
        return {
            success: true,
            preview: {
                mode: 'frame', content: 'Choose a color', embeds: [], warnings: [],
                tokens: { values: {}, used: [] }, action,
            },
        };
    }

    const ctx = {
        on(target, type, handler) { target.addEventListener(type, handler); },
        fetchJSON(url, options) {
            options = options || {};
            const method = options.method || 'GET';
            const body = options.body ? JSON.parse(options.body) : null;
            calls.push({ url, method, body });
            if (url === '/api/shop-publisher/designs' && method === 'GET') {
                return Promise.resolve({ success: true, designs: savedRecord ? [savedRecord] : [] });
            }
            if (url === '/api/shop-publisher/designs' && method === 'POST') {
                savedRecord = {
                    id: 42, name: body.name, source_template_name: body.source_template_name || null,
                    design: JSON.parse(JSON.stringify(body.design)),
                };
                return Promise.resolve({ success: true, design: JSON.parse(JSON.stringify(savedRecord)) });
            }
            if (url === '/api/shop-publisher/catalog') return Promise.resolve({ products: COLORS, templates: [] });
            if (url === '/api/shop-publisher/categories') return Promise.resolve({ categories: [] });
            if (url === '/api/shop-publisher/preview' && method === 'POST') return Promise.resolve(previewFor(body));
            return Promise.reject(Error('unexpected request ' + method + ' ' + url));
        },
        isDestroyed() { return false; },
    };

    function loadSavedDesign() {
        const select = root.querySelector('#sd-design-select');
        select.value = '42';
        select.dispatch('change');
        root.querySelector('#sd-design-load').dispatch('click');
    }
    function menuInput(index) {
        const item = root.querySelector('#sd-action-menus').children[index];
        return item && item.querySelectorAll('input').find(input =>
            input.getAttribute('data-menu-index') === String(index));
    }
    function setMenuPlaceholder(index, value) {
        const input = menuInput(index);
        input.value = value;
        root.querySelector('#sd-action-menus').dispatch('input', { target: input });
    }
    function entryRow(productId) {
        return root.querySelector('#sd-action-entries').children.find(entry =>
            entry.getAttribute('data-action-product-id') === String(productId));
    }
    function setEntryMenu(productId, menuIndex) {
        const row = entryRow(productId);
        const assignment = row.querySelectorAll('select').find(select =>
            select.getAttribute('data-action-field') === 'menu_index');
        assignment.value = String(menuIndex);
        root.querySelector('#sd-action-entries').dispatch('change', { target: assignment });
    }
    function setTargetMenu(index) {
        const target = root.querySelector('#sd-action-menu-target');
        target.value = String(index);
        target.dispatch('change');
    }
    function addChoice(productId) {
        const select = root.querySelector('#sd-action-product');
        select.value = String(productId);
        root.querySelector('#sd-action-add').dispatch('click');
    }
    function menuCounts() {
        return root.querySelector('#sd-action-menus').children.map(item => {
            const text = deepText(item);
            const match = text.match(/(\d+)\/(\d+) choices/);
            return match ? Number(match[1]) : -1;
        });
    }
    function menuOperation(index, operation) {
        const item = root.querySelector('#sd-action-menus').children[index];
        const button = item.querySelectorAll('button').find(candidate =>
            candidate.getAttribute('data-menu-operation') === operation);
        root.querySelector('#sd-action-menus').dispatch('click', { target: button });
    }

    pages['shop-designer'].init(root, ctx);
    await settle();
    loadSavedDesign();
    await settle();

    assert(root.querySelector('#sd-action-entries').children.length === 10 &&
        root.querySelector('#sd-action-menus').children.length === 1 &&
        menuInput(0).value === 'Choose one of the first colors' &&
        root.querySelector('#sd-action-menu-target-row').hidden,
        'a legacy single Select restores as one editable menu without changing choices');
    const legacyFirst = entryRow(COLORS[0].id).querySelectorAll('input');
    assert(legacyFirst.some(input => input.getAttribute('data-action-field') === 'label' && input.value === 'Legacy label 01') &&
        legacyFirst.some(input => input.getAttribute('data-action-field') === 'description' && input.value === 'Legacy price 1') &&
        legacyFirst.some(input => input.getAttribute('data-action-field') === 'emoji' && input.value === '🎨'),
        'legacy choice labels, descriptions, emojis, and IDs survive load');

    const rosterBefore = root.querySelector('#sd-roster').children.map(item =>
        Number(item.getAttribute('data-roster-id')));
    assert(rosterBefore.join(',') === COLORS.map(color => color.id).join(','),
        'menu editing starts from the saved root roster and does not synthesize product data');

    const kindSelect = root.querySelector('#sd-action-kind');
    kindSelect.value = 'select_menu';
    kindSelect.dispatch('change');
    const addMenu = root.querySelector('#sd-action-add-menu');
    assert(!addMenu.hidden && addMenu.textContent === 'Add Select Menu',
        'Select configuration exposes the dynamic Add Select Menu control');
    addMenu.dispatch('click');
    root.querySelector('#sd-action-add-menu').dispatch('click');
    assert(root.querySelector('#sd-action-menus').children.length === 3 &&
        root.querySelector('#sd-action-menu-target-row').hidden === false && menuCounts().join(',') === '10,0,0',
        'one legacy list can grow to three independently-counted Select Menus');

    setMenuPlaceholder(0, 'Primary colors');
    setMenuPlaceholder(1, 'Secondary colors');
    setMenuPlaceholder(2, 'Special colors');

    // Reassign four existing products and add ten more with a deliberately
    // uneven 6/7/7 distribution; no equal-count UI rule is imposed.
    for (const color of COLORS.slice(6, 10)) setEntryMenu(color.id, 1);
    setTargetMenu(1);
    for (const color of COLORS.slice(10, 13)) addChoice(color.id);
    setTargetMenu(2);
    for (const color of COLORS.slice(13, 20)) addChoice(color.id);
    assert(root.querySelector('#sd-action-entries').children.length === 20 &&
        menuCounts().join(',') === '6,7,7',
        'choices can be assigned to each menu with independent counts below Discord’s 25-option cap');

    // Move Menu 3 ahead of Menu 2. Entries keep their menu assignments and
    // local ordering while the displayed menu order changes.
    menuOperation(2, 'up');
    assert(root.querySelector('#sd-action-menus').children.length === 3 &&
        menuInput(0).value === 'Primary colors' && menuInput(1).value === 'Special colors' &&
        menuInput(2).value === 'Secondary colors' && menuCounts().join(',') === '6,7,7',
        'menus can be reordered without losing placeholders, assignments, or choices');

    await autoCheck();
    const previewCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
    assert(previewCall && previewCall.body.action.menus.length === 3 &&
        previewCall.body.action.menus.map(menu => menu.placeholder).join('|') ===
            'Primary colors|Special colors|Secondary colors',
        'Preview request sends all three ordered Select Menu placeholders');
    assert(previewCall && previewCall.body.id === 42,
        'Preview uses the loaded saved Design ID so its callback IDs match publication');
    const expectedMenuIndexes = COLORS.slice(0, 20).map((color, index) =>
        index < 6 ? 0 : (index < 13 ? 2 : 1));
    assert(previewCall && previewCall.body.action.entries.map(entry => entry.menu_index).join(',') ===
        expectedMenuIndexes.join(','),
        'Preview request preserves every per-choice assignment after menu reorder');
    const previewText = deepText(root.querySelector('#sd-preview-purchase'));
    assert(previewText.includes('Select Menu 1') && previewText.includes('Select Menu 2') &&
        previewText.includes('Select Menu 3') && previewText.includes('Primary colors') &&
        previewText.includes('Special colors') && previewText.includes('Secondary colors'),
        'complete preview visually renders every configured menu in its reordered position');
    assert(previewText.includes('shop_buy_sel_42_0') && previewText.includes('shop_buy_sel_42_1') &&
        previewText.includes('shop_buy_sel_42_2'),
        'preview exposes a distinct callback ID for each menu');

    root.querySelector('#sd-design-name').value = 'Twenty colors across three menus';
    root.querySelector('#sd-design-name').dispatch('input');
    root.querySelector('#sd-design-save').dispatch('click');
    await settle();
    let saveCall = calls.filter(call => call.url === '/api/shop-publisher/designs' && call.method === 'POST').slice(-1)[0];
    assert(saveCall && saveCall.body.design.action.menus.length === 3 &&
        saveCall.body.design.action.entries.length === 20 &&
        saveCall.body.design.action.entries.every((entry, index) => entry.product_id === COLORS[index].id),
        'Save persists all menu settings and unchanged product IDs/order through the existing Design endpoint');
    assert(saveCall && saveCall.body.design.action.entries.map(entry => entry.menu_index).join(',') ===
        expectedMenuIndexes.join(','),
        'Save stores every reordered menu assignment without a commerce snapshot');
    assert(savedRecord && root.querySelector('#sd-dirty').hidden === true &&
        JSON.stringify(COLORS) === originalCatalog,
        'the save returns to a clean baseline and leaves catalog product data untouched');

    pages['shop-designer'].destroy();
    dom = createDom();
    root = newRoot(dom);
    pages['shop-designer'].init(root, ctx);
    await settle();
    loadSavedDesign();
    await settle();
    assert(root.querySelector('#sd-action-menus').children.length === 3 &&
        menuInput(0).value === 'Primary colors' && menuInput(1).value === 'Special colors' &&
        menuInput(2).value === 'Secondary colors' && menuCounts().join(',') === '6,7,7',
        'a fresh Designer load restores three menus, their order, placeholders, and uneven distribution');
    assert(root.querySelector('#sd-action-entries').children.length === 20 &&
        root.querySelector('#sd-action-entries').children.every((entry, index) =>
            Number(entry.getAttribute('data-action-product-id')) === COLORS[index].id),
        'fresh load preserves all twenty existing product IDs and their order');

    // Removing a non-empty menu reassigns its entries without deleting product
    // mappings, then the updated two-menu state also persists and reloads.
    menuOperation(2, 'remove');
    assert(root.querySelector('#sd-action-menus').children.length === 2 &&
        root.querySelector('#sd-action-entries').children.length === 20 &&
        menuCounts().join(',') === '13,7',
        'deleting a menu redistributes its choices within Discord limits instead of deleting entries');
    const afterRemoveIndexes = root.querySelector('#sd-action-entries').children.map(entry => {
        const select = entry.querySelectorAll('select').find(node => node.getAttribute('data-action-field') === 'menu_index');
        return Number(select.value);
    });
    assert(afterRemoveIndexes.filter(index => index === 0).length === 13 &&
        afterRemoveIndexes.filter(index => index === 1).length === 7,
        'menu deletion rewrites indices consistently while preserving every choice');

    root.querySelector('#sd-design-name').value = 'Twenty colors across two menus';
    root.querySelector('#sd-design-name').dispatch('input');
    root.querySelector('#sd-design-save').dispatch('click');
    await settle();
    saveCall = calls.filter(call => call.url === '/api/shop-publisher/designs' && call.method === 'POST').slice(-1)[0];
    assert(saveCall && saveCall.body.design.action.menus.length === 2 &&
        saveCall.body.design.action.entries.length === 20,
        'Save after menu deletion persists the remaining two lists without losing choices');

    pages['shop-designer'].destroy();
    dom = createDom();
    root = newRoot(dom);
    pages['shop-designer'].init(root, ctx);
    await settle();
    loadSavedDesign();
    await settle();
    assert(root.querySelector('#sd-action-menus').children.length === 2 &&
        menuCounts().join(',') === '13,7' &&
        root.querySelector('#sd-action-entries').children.length === 20,
        'a fresh reload restores the saved two-menu configuration after deletion');

    // Discord permits five component rows, not a designer-specific two-menu
    // cap. The Add control disables only when the real five-row limit is met.
    root.querySelector('#sd-action-add-menu').dispatch('click');
    root.querySelector('#sd-action-add-menu').dispatch('click');
    root.querySelector('#sd-action-add-menu').dispatch('click');
    assert(root.querySelector('#sd-action-menus').children.length === 5 &&
        root.querySelector('#sd-action-add-menu').disabled &&
        root.querySelector('#sd-action-add-menu').textContent === 'Discord menu limit reached',
        'the UI allows up to Discord’s actual five Select Menu rows and blocks a sixth');

    // Each menu gets its own Discord option limit. Fill the existing 13/7
    // groups and three newly-created groups to exactly 25 each: 125 total is
    // valid even though it exceeds the old global 25-entry cap.
    setTargetMenu(0);
    for (const color of COLORS.slice(20)) addChoice(color.id);
    assert(root.querySelector('#sd-action-entries').children.length === 125 &&
        menuCounts().join(',') === '25,25,25,25,25' &&
        root.querySelector('#sd-action-add').disabled,
        'the Designer supports five independently full menus (125 choices total) and rejects a 26th choice per menu');
    await autoCheck();
    const fullPreviewCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
    assert(fullPreviewCall && fullPreviewCall.body.action.menus.length === 5 &&
        fullPreviewCall.body.action.entries.length === 125 &&
        fullPreviewCall.body.action.entries.every(entry => Number.isInteger(entry.menu_index)) &&
        fullPreviewCall.body.action.entries.filter(entry => entry.menu_index === 0).length === 25 &&
        fullPreviewCall.body.action.entries.filter(entry => entry.menu_index === 1).length === 25 &&
        fullPreviewCall.body.action.entries.filter(entry => entry.menu_index === 2).length === 25 &&
        fullPreviewCall.body.action.entries.filter(entry => entry.menu_index === 3).length === 25 &&
        fullPreviewCall.body.action.entries.filter(entry => entry.menu_index === 4).length === 25,
        'Preview accepts and sends exactly 25 ordered choices under each of the five unique menu IDs');

    root.querySelector('#sd-design-name').value = 'Five full Select Menus';
    root.querySelector('#sd-design-name').dispatch('input');
    root.querySelector('#sd-design-save').dispatch('click');
    await settle();
    saveCall = calls.filter(call => call.url === '/api/shop-publisher/designs' && call.method === 'POST').slice(-1)[0];
    assert(saveCall && saveCall.body.design.action.menus.length === 5 &&
        saveCall.body.design.action.entries.length === 125 &&
        saveCall.body.design.action.entries.filter(entry => entry.menu_index === 4).length === 25,
        'Save persists all 125 menu choices, including the fifth menu, through the existing Design endpoint');

    pages['shop-designer'].destroy();
    dom = createDom();
    root = newRoot(dom);
    pages['shop-designer'].init(root, ctx);
    await settle();
    loadSavedDesign();
    await settle();
    assert(root.querySelector('#sd-action-menus').children.length === 5 &&
        root.querySelector('#sd-action-entries').children.length === 125 &&
        menuCounts().join(',') === '25,25,25,25,25',
        'fresh load restores every option across five full Select Menus with no global-count truncation');

    pages['shop-designer'].destroy();
    console.log('\n' + pass + '/' + (pass + fail) + ' checks passed.');
    if (fail) process.exitCode = 1;
}
main().catch(error => { console.error(error); process.exitCode = 1; });
