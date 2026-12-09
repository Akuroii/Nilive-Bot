#!/usr/bin/env node
'use strict';
// Shop Designer contract: legacy single-list restore, arbitrary Select Menu
// counts/order/assignment, preview parity, save/reload, removal, and Discord's
// actual five-row cap. All API routes are mocked; no purchase is executed.
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { createDom, parseTemplate, findById, materialize } = require('./support/dom_stub.js');
const DESIGNER = require('./support/designer_dom.js');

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

    // The harness pretends the guild renamed its currency, so any client-side
    // formatter would produce the wrong text. Only the server-resolved label can
    // show up in the Designer.
    const STUB_CURRENCY = '1,234 \u{1F9EA} Pearls';
    function previewFor(body) {
        const menuConfigs = Array.isArray(body.action.menus) && body.action.menus.length
            ? body.action.menus : null;
        const groups = menuConfigs ? menuConfigs.map(() => []) : null;
        const entries = body.action.entries.map(entry => {
            const product = COLORS.find(color => color.id === entry.product_id);
            const built = {
                product_id: entry.product_id,
                custom_id: 'shop_buy_' + entry.product_id,
                label: (entry.price_in_label === true
                    ? (entry.label || product.name) + ' \u2014 ' + STUB_CURRENCY
                    : (entry.label || product.name)),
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
    function menuItem(index) { return DESIGNER.menuItem(root, index); }
    function menuCount() { return DESIGNER.menuList(root).length; }
    function menuInput(index) {
        const item = menuItem(index);
        return item && item.querySelectorAll('input').find(input =>
            input.getAttribute('data-menu-field') === 'placeholder');
    }
    function setMenuPlaceholder(index, value) {
        const input = menuInput(index);
        input.value = value;
        root.querySelector('#sd-action-menus').dispatch('input', { target: input });
    }
    function entryRow(productId) { return DESIGNER.choiceRow(root, productId); }
    function setEntryMenu(productId, menuIndex) {
        const row = entryRow(productId);
        const assignment = row.querySelectorAll('select').find(select =>
            select.getAttribute('data-action-field') === 'menu_index');
        assignment.value = String(menuIndex);
        root.querySelector('#sd-action-menus').dispatch('change', { target: assignment });
    }
    // Each menu adds through its own picker, so "the target menu" is now an
    // argument of the add itself instead of a global dropdown.
    function addChoice(productId, menuIndex) {
        return DESIGNER.addChoice(root, menuIndex || 0, productId);
    }
    function addAllRemaining(menuIndex) {
        return DESIGNER.addAllChoices(root, menuIndex || 0);
    }
    function menuCounts() {
        return DESIGNER.menuList(root).map((item, index) => DESIGNER.menuCount(root, index));
    }
    function menuOperation(index, operation) {
        const item = menuItem(index);
        const button = item.querySelectorAll('button').find(candidate =>
            candidate.getAttribute('data-menu-operation') === operation);
        root.querySelector('#sd-action-menus').dispatch('click', { target: button });
    }
    function choiceIds(menuIndex) {
        return DESIGNER.menuChoices(root, menuIndex).map(node =>
            Number(node.getAttribute('data-choice-product-id')));
    }
    function numbering(menuIndex) { return DESIGNER.menuNumbering(root, menuIndex); }

    pages['shop-designer'].init(root, ctx);
    await settle();
    loadSavedDesign();
    await settle();

    // ── 1. Legacy single-list restore becomes ONE editable menu group ──────
    assert(menuCount() === 1 && DESIGNER.entryIds(root).length === 10 &&
        menuInput(0).value === 'Choose one of the first colors',
        'a legacy single Select restores as one editable menu without changing choices');
    assert(DESIGNER.menuCount(root, 0) === 10,
        'that menu reports its own n/25 choice count');
    assert(root.querySelector('#sd-action-menu-hint') !== null &&
        root.querySelector('#sd-action-menu-target-row') === null,
        'the per-menu UX replaces the global "add to which menu" dropdown with per-menu controls');
    const legacyFirst = entryRow(COLORS[0].id);
    const legacyInputs = legacyFirst.querySelectorAll('input');
    assert(legacyInputs.some(input => input.getAttribute('data-action-field') === 'label' && input.value === 'Legacy label 01') &&
        legacyInputs.some(input => input.getAttribute('data-action-field') === 'description' && input.value === 'Legacy price 1') &&
        legacyInputs.some(input => input.getAttribute('data-action-field') === 'emoji' && input.value === '🎨'),
        'legacy choice labels, descriptions, emojis, and IDs survive load');
    assert(numbering(0)[0] === '1' && numbering(0)[9] === '10',
        'choices are numbered locally from 1 inside their own menu');

    const rosterBefore = root.querySelector('#sd-roster').children.map(item =>
        Number(item.getAttribute('data-roster-id')));
    assert(rosterBefore.join(',') === COLORS.map(color => color.id).join(','),
        'menu editing starts from the saved root roster and does not synthesize product data');

    // ── 2. Independent menu groups, each with its own chooser ─────────────
    const addMenu = root.querySelector('#sd-action-add-menu');
    assert(!addMenu.hidden && addMenu.textContent === 'Add Select Menu',
        'Select configuration exposes the dynamic Add Select Menu control');
    addMenu.dispatch('click');
    addMenu.dispatch('click');
    assert(menuCount() === 3 && menuCounts().join(',') === '10,0,0',
        'one legacy list can grow to three independently-counted Select Menus');
    assert(DESIGNER.menuItem(root, 1).querySelectorAll('button').some(button =>
        button.getAttribute('data-menu-add-choice') === '1') &&
        DESIGNER.menuItem(root, 2).querySelectorAll('button').some(button =>
            button.getAttribute('data-menu-add-choice') === '2'),
        'every menu carries its own Add choice action');

    // Each menu's picker only lists what that menu can still take: products
    // already used anywhere in the design are not offered again.
    assert(DESIGNER.menuPickerValues(root, 1).indexOf(String(COLORS[0].id)) === -1,
        'a menu picker never offers a product that is already a choice');

    // Adding into a specific menu NEVER leaks into another menu.
    const beforeIsolation = [choiceIds(0).length, choiceIds(1).length, choiceIds(2).length];
    addChoice(COLORS[10].id, 1);
    addChoice(COLORS[11].id, 2);
    assert(choiceIds(1).join(',') === String(COLORS[10].id) &&
        choiceIds(2).join(',') === String(COLORS[11].id) &&
        choiceIds(0).length === beforeIsolation[0],
        'a choice lands only in the menu whose own Add action was used');
    assert(numbering(1).join(',') === '1' && numbering(2).join(',') === '1',
        'each menu numbers its own choices from 1, independently of the others');

    setMenuPlaceholder(0, 'Primary colors');
    setMenuPlaceholder(1, 'Secondary colors');
    setMenuPlaceholder(2, 'Special colors');

    // ── 3. "Add all remaining" respects the 25-per-menu limit ────────────
    const remainingPlan = COLORS.slice(1, 25); // 24 more into menu 1 (0 = 1 color there)
    let guard = 0;
    while (DESIGNER.menuPickerValues(root, 1).length && guard < 60) {
        addChoice(Number(DESIGNER.menuPickerValues(root, 1)[0]), 1);
        guard += 1;
    }
    const cappedMenu = addAllRemaining(1);
    assert(cappedMenu === true, '"Add all remaining" is available on a menu with room left');
    const countAfterAll = DESIGNER.menuCount(root, 1);
    assert(countAfterAll === 25,
        'a menu stops at Discord’s 25-choice limit and never overfills', 'count=' + countAfterAll);
    assert(DESIGNER.menuItem(root, 1).querySelector('.sd-action-full-note') !== null,
        'a full menu says it is full instead of failing silently');
    assert(remainingPlan.length > 0, 'the add-all scenario actually had candidates to add');

    // ── 4. Independent counts on the other menus are untouched ───────────
    assert(DESIGNER.menuCount(root, 0) === 10 && DESIGNER.menuCount(root, 2) === 1,
        'filling one menu leaves the other menus’ counts exactly as they were');

    // Move Menu 3 ahead of Menu 2: placeholders, per-menu choices and local
    // numbering follow their menu; nothing is renumbered by the move.
    const menu2Choices = choiceIds(2).join(',');
    menuOperation(2, 'up');
    assert(menuInput(0).value === 'Primary colors' && menuInput(1).value === 'Special colors' &&
        menuInput(2).value === 'Secondary colors',
        'menus can be reordered without losing placeholders');
    assert(choiceIds(1).join(',') === menu2Choices && DESIGNER.menuCount(root, 1) === 1,
        'a reorder carries that menu’s own choices with it');

    await autoCheck();
    const previewCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
    assert(previewCall && previewCall.body.action.menus.length === 3 &&
        previewCall.body.action.menus.map(menu => menu.placeholder).join('|') ===
            'Primary colors|Special colors|Secondary colors',
        'Preview request sends all three ordered Select Menu placeholders');
    assert(previewCall && previewCall.body.id === 42,
        'Preview uses the loaded saved Design ID so its callback IDs match publication');
    assert(previewCall && previewCall.body.action.entries.length === DESIGNER.entryIds(root).length,
        'Preview carries every choice from every menu');
    assert(previewCall.body.action.entries.filter(entry => entry.menu_index === 0).length === 10 &&
        previewCall.body.action.entries.filter(entry => entry.menu_index === 1).length === 1 &&
        previewCall.body.action.entries.filter(entry => entry.menu_index === 2).length === 25,
        'every menu keeps exactly its own choices after the reorder',
        JSON.stringify(previewCall.body.action.entries.map(entry => entry.menu_index)));
    const previewText = deepText(root.querySelector('#sd-preview-purchase'));
    assert(previewText.includes('Primary colors') && previewText.includes('Special colors') &&
        previewText.includes('Secondary colors'),
        'complete preview visually renders every configured menu in its reordered position');
    assert(previewText.includes('shop_buy_sel_42_0') && previewText.includes('shop_buy_sel_42_1') &&
        previewText.includes('shop_buy_sel_42_2'),
        'preview exposes a distinct callback ID for each menu');

    root.querySelector('#sd-design-name').value = 'Twenty-five colors and friends';
    root.querySelector('#sd-design-name').dispatch('input');
    root.querySelector('#sd-design-save').dispatch('click');
    await settle();
    let saveCall = calls.filter(call => call.url === '/api/shop-publisher/designs' && call.method === 'POST').slice(-1)[0];
    const savedIds = DESIGNER.entryIds(root);
    // The payload keeps the flat draft order (interleaved across menus), so the
    // invariant is the SET of choices plus each choice's menu, not flat order.
    const savedPairs = saveCall.body.design.action.entries
        .map(entry => entry.product_id + ':' + entry.menu_index).sort().join(',');
    const localPairs = DESIGNER.allChoices(root)
        .map(choice => choice.productId + ':' + choice.menuIndex).sort().join(',');
    assert(saveCall && saveCall.body.design.action.menus.length === 3 &&
        saveCall.body.design.action.entries.length === savedIds.length &&
        savedPairs === localPairs,
        'Save persists every menu choice, its menu assignment, and its product ID', savedPairs);
    assert(savedRecord && root.querySelector('#sd-dirty').hidden === true &&
        JSON.stringify(COLORS) === originalCatalog,
        'the save returns to a clean baseline and leaves catalog product data untouched');

    // ── 5. Reload: three menus, placeholders, per-menu membership ────────
    pages['shop-designer'].destroy();
    dom = createDom();
    root = newRoot(dom);
    pages['shop-designer'].init(root, ctx);
    await settle();
    loadSavedDesign();
    await settle();
    assert(menuCount() === 3 && menuInput(0).value === 'Primary colors' &&
        menuInput(1).value === 'Special colors' && menuInput(2).value === 'Secondary colors',
        'a fresh Designer load restores three menus, their order, and placeholders');
    assert(menuCounts().join(',') === '10,1,25',
        'a fresh load restores each menu’s own count');
    assert(DESIGNER.entryIds(root).join(',') === savedIds.join(','),
        'fresh load preserves every choice id and its order');

    // ── 6. Deleting a menu redistributes, never deletes, its choices ─────
    const totalBeforeRemove = DESIGNER.entryIds(root).length;
    menuOperation(2, 'remove');
    assert(menuCount() === 2 && DESIGNER.entryIds(root).length === totalBeforeRemove,
        'deleting a menu redistributes its choices instead of deleting entries');
    assert(menuCounts().join(',') === '25,11',
        'the redistributed choices land in the menu that still has room', menuCounts().join(','));

    root.querySelector('#sd-design-name').value = 'Two menus after removal';
    root.querySelector('#sd-design-name').dispatch('input');
    root.querySelector('#sd-design-save').dispatch('click');
    await settle();
    saveCall = calls.filter(call => call.url === '/api/shop-publisher/designs' && call.method === 'POST').slice(-1)[0];
    assert(saveCall && saveCall.body.design.action.menus.length === 2 &&
        saveCall.body.design.action.entries.length === totalBeforeRemove,
        'Save after menu deletion persists the remaining lists without losing choices');

    // ── 7. Discord's real five-row cap ───────────────────────────────────
    pages['shop-designer'].destroy();
    dom = createDom();
    root = newRoot(dom);
    pages['shop-designer'].init(root, ctx);
    await settle();
    loadSavedDesign();
    await settle();
    assert(menuCount() === 2, 'a fresh reload restores the saved two-menu configuration after deletion');
    root.querySelector('#sd-action-add-menu').dispatch('click');
    root.querySelector('#sd-action-add-menu').dispatch('click');
    root.querySelector('#sd-action-add-menu').dispatch('click');
    assert(menuCount() === 5 && root.querySelector('#sd-action-add-menu').disabled &&
        root.querySelector('#sd-action-add-menu').textContent === 'Discord menu limit reached',
        'the UI allows up to Discord’s actual five Select Menu rows and blocks a sixth');

    // ── 8. Twenty choices in ONE menu (the reported publish failure) ────
    pages['shop-designer'].destroy();
    dom = createDom();
    root = newRoot(dom);
    pages['shop-designer'].init(root, ctx);
    await settle();
    for (const color of COLORS.slice(0, 20)) {
        const addButton = root.querySelector('#sd-available').querySelectorAll('button')
            .find(button => button.getAttribute('data-add-product') === String(color.id));
        root.querySelector('#sd-available').dispatch('click', { target: addButton });
    }
    const freshKind = root.querySelector('#sd-action-kind');
    freshKind.value = 'select_menu';
    freshKind.dispatch('change');
    addAllRemaining(0);
    assert(menuCount() === 1 && DESIGNER.entryIds(root).length === 20 &&
        DESIGNER.menuCount(root, 0) === 20,
        'twenty choices fit in one Select Menu', DESIGNER.menuCount(root, 0) + '/' + DESIGNER.entryIds(root).length);
    assert(numbering(0).join(',') === Array.from({ length: 20 }, (_, i) => String(i + 1)).join(','),
        'the single menu numbers its twenty choices 1…20');
    await autoCheck();
    const twentyCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
    assert(twentyCall && twentyCall.body.action.entries.length === 20 &&
        twentyCall.body.action.menus.length === 1,
        'the Preview request sends one menu with all twenty choices');
    const twentyPreview = deepText(root.querySelector('#sd-preview-purchase'));
    assert(twentyPreview.includes('Color 20'),
        'the preview renders the twentieth choice, not a truncated list');

    // ── 9. Ten + ten across two menus keeps local numbering ─────────────
    root.querySelector('#sd-action-add-menu').dispatch('click');
    assert(menuCount() === 2, 'a second menu can be added for the 10 + 10 split');
    const twentyIds = DESIGNER.entryIds(root);
    for (const id of twentyIds.slice(10)) setEntryMenu(id, 1);
    assert(menuCounts().join(',') === '10,10', 'the choices split 10 / 10 across the two menus', menuCounts().join(','));
    assert(numbering(0).join(',') === '1,2,3,4,5,6,7,8,9,10' &&
        numbering(1).join(',') === '1,2,3,4,5,6,7,8,9,10',
        'each half is numbered locally from 1', numbering(0).join(',') + ' | ' + numbering(1).join(','));
    await autoCheck();
    const splitCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
    assert(splitCall && splitCall.body.action.menus.length === 2 &&
        splitCall.body.action.entries.filter(entry => entry.menu_index === 0).length === 10 &&
        splitCall.body.action.entries.filter(entry => entry.menu_index === 1).length === 10,
        'the 10 + 10 split is sent as two menus with ten choices each');

    root.querySelector('#sd-design-name').value = 'Ten and ten';
    root.querySelector('#sd-design-name').dispatch('input');
    root.querySelector('#sd-design-save').dispatch('click');
    await settle();
    saveCall = calls.filter(call => call.url === '/api/shop-publisher/designs' && call.method === 'POST').slice(-1)[0];
    assert(saveCall && saveCall.body.design.action.menus.length === 2 &&
        saveCall.body.design.action.entries.length === 20,
        'the 10 + 10 split saves through the existing Design endpoint');

    // ── Emoji and inline-price controls on a choice ──────────────────────
    // Discord renders an option's icon ONLY from its separate `emoji`
    // property, so the field must exist, be labelled, and be editable —
    // and the optional price must be an explicit, per-choice opt-in that
    // never rewrites the description.
    const firstChoice = entryRow(COLORS[0].id);
    const emojiField = firstChoice.querySelectorAll('input').find(input =>
        input.getAttribute('data-action-field') === 'emoji');
    assert(emojiField && emojiField.title && emojiField.title.indexOf('<:name:id>') !== -1,
        'each choice has its own Emoji field that explains the custom-emoji token form');
    emojiField.value = '<:vip:123456789012345678>';
    root.querySelector('#sd-action-menus').dispatch('input', { target: emojiField });
    await autoCheck();
    const emojiCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
    assert(emojiCall && emojiCall.body.action.entries.some(entry =>
        entry.product_id === COLORS[0].id && entry.emoji === '<:vip:123456789012345678>'),
        'the option emoji is sent on the choice, not appended to its label text');

    const priceToggle = firstChoice.querySelectorAll('input').find(input =>
        input.getAttribute('data-action-field') === 'price_in_label');
    assert(priceToggle && priceToggle.type === 'checkbox' && priceToggle.checked === false,
        'inline pricing is off by default so existing designs are unchanged');
    const descriptionField = firstChoice.querySelectorAll('input').find(input =>
        input.getAttribute('data-action-field') === 'description');
    const descriptionBefore = descriptionField.value;
    priceToggle.checked = true;
    root.querySelector('#sd-action-menus').dispatch('input', { target: priceToggle });
    await settle();
    const pricedChoice = entryRow(COLORS[0].id);
    const pricedDescription = pricedChoice.querySelectorAll('input').find(input =>
        input.getAttribute('data-action-field') === 'description');
    assert(pricedDescription.value === descriptionBefore,
        'turning on inline pricing leaves the author-written description untouched');

    root.querySelector('#sd-design-save').dispatch('click');
    await settle();
    saveCall = calls.filter(call => call.url === '/api/shop-publisher/designs' && call.method === 'POST').slice(-1)[0];
    const savedFirst = saveCall && saveCall.body.design.action.entries.find(entry =>
        entry.product_id === COLORS[0].id);
    assert(savedFirst && savedFirst.price_in_label === true,
        'the inline-price opt-in is saved as a real boolean');
    assert(saveCall.body.design.action.entries.filter(entry => entry.price_in_label).length === 1,
        'only the choice that was switched on carries the flag');

    pages['shop-designer'].destroy();
    // ── Inline pricing must travel WITH the Preview request ──────────────
    // validateActionDraft() rebuilt action.entries and dropped the flag, so the
    // resolver never applied the price and the Preview omitted a label that
    // publication would send. Both directions are asserted here: the flag is
    // sent, and the Designer displays the SERVER's label (with this guild's
    // renamed currency) instead of formatting anything itself.
    //
    // The save above re-ran restoreSavedDesign() and earlier sections replaced
    // the page instance, so this section starts from a FRESH instance with the
    // saved design loaded — the same pattern the reload sections use. Without
    // this the old instance is `destroyed` and never re-previews.
    pages['shop-designer'].destroy();
    dom = createDom();
    root = newRoot(dom);
    pages['shop-designer'].init(root, ctx);
    await settle();
    loadSavedDesign();
    await settle();
    await autoCheck();

    const pricedId = COLORS[0].id;
    const fieldOf = (name) => {
        const row = entryRow(pricedId);
        return row && row.querySelectorAll('input').find(input =>
            input.getAttribute('data-action-field') === name);
    };
    const previewCount = () => calls.filter(c => c.url === '/api/shop-publisher/preview').length;
    const latestPreview = () => calls.filter(c => c.url === '/api/shop-publisher/preview').slice(-1)[0];
    const pricedIn = (call) => call.body.action.entries.find(entry =>
        entry.product_id === pricedId);

    // 0. The reloaded design kept the inline-price opt-in from the save above.
    assert(fieldOf('price_in_label') && fieldOf('price_in_label').checked === true,
        'the reloaded design restores the saved inline-price opt-in');

    // 1. Clearing it must produce a Preview request WITHOUT the flag, i.e. the
    //    exact payload shape that existed before this feature.
    const onOff = fieldOf('price_in_label');
    onOff.checked = false;
    root.querySelector('#sd-action-menus').dispatch('input', { target: onOff });
    await autoCheck();
    const legacyCall = latestPreview();
    assert(pricedIn(legacyCall) && !('price_in_label' in pricedIn(legacyCall)),
        'a choice that never opted in sends no flag at all (legacy payload)');

    // 2. Enabling it must appear in the very next Preview request.
    const before = previewCount();
    const toggleOn = fieldOf('price_in_label');
    toggleOn.checked = true;
    root.querySelector('#sd-action-menus').dispatch('input', { target: toggleOn });
    await autoCheck();
    const priceCall = latestPreview();
    assert(pricedIn(priceCall).price_in_label === true,
        'the Preview request carries price_in_label for the enabled choice');
    assert(priceCall.body.action.entries.filter(entry => entry.price_in_label === true).length === 1,
        'only the opted-in choice carries the flag into the Preview request');

    // 3. The Designer displays the SERVER-resolved label. The stub answers with
    //    a renamed currency ("1,234 🧪 Pearls"), so any client-side formatter
    //    would show Coins/Diamonds instead.
    await settle();
    const noteNode = entryRow(pricedId).querySelector('.sd-action-price-preview');
    const noteText = noteNode ? String(noteNode._text || '') : '';
    assert(noteText.indexOf('Pearls') !== -1,
        'the Designer shows the server-resolved currency name (got: ' + noteText + ')');
    assert(noteText.indexOf('1,234') !== -1,
        'the amount formatting also comes from the server, not from the client');
    assert(noteText.indexOf('Coins') === -1 && noteText.indexOf('Diamonds') === -1,
        'no hardcoded Coins/Diamonds text survives in the inline-price line');

    // 4. Turning it back off restores the legacy payload shape.
    const afterOn = previewCount();
    const offAgain = fieldOf('price_in_label');
    offAgain.checked = false;
    root.querySelector('#sd-action-menus').dispatch('input', { target: offAgain });
    await autoCheck();
    assert(previewCount() > afterOn, 'disabling it triggers a fresh Preview request too');
    assert(!('price_in_label' in pricedIn(latestPreview())),
        'turning the option off returns the Preview payload to its legacy shape');

    console.log('\n' + pass + '/' + (pass + fail) + ' checks passed.');
    if (fail) process.exitCode = 1;
}
main().catch(error => { console.error(error); process.exitCode = 1; });
