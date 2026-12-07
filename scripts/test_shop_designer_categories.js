#!/usr/bin/env node
'use strict';
// M4 regression harness: Category Management inside the Product Catalog area.
//   1. create  2. edit (load values + save + reflect)  3. delete with confirmation
//   4. products become "No category" after deletion  5. assign / unassign products
//   6. immediate filter + catalog updates  7. empty category list / empty catalog
//   8. invalid input + server-side errors  9. failed requests + retry
//  10. category filter never touches the roster  11. design + unsaved edits preserved
//  12. stale async responses never overwrite newer UI state
// Real designer module + real template; only HTTP is faked. Existing API contracts only.
const fs = require('fs'), path = require('path'), vm = require('vm');
const { createDom, parseTemplate, findById, materialize } = require('./support/dom_stub.js');
let pass = 0, fail = 0;
function assert(ok, label, detail) {
    if (ok) { pass += 1; console.log('  PASS', label); }
    else { fail += 1; console.log('  FAIL', label, detail || ''); }
}
const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));
const tick = () => sleep(0);

const rootDir = path.join(__dirname, '..');
const js = (...parts) => path.join(rootDir, 'dashboard', 'static', 'js', ...parts);
const templatePath = path.join(rootDir, 'dashboard', 'templates', 'manage', 'shopdesigner.html');

function product(id, name, categoryId) {
    return {
        id, name, type: 'custom', price: 20, price_diamonds: null, enabled: 1,
        current_stock: null, max_stock: null, prestige_tier: null, featured: 0,
        category_id: categoryId, option_of_id: null,
    };
}

function bootDesigner(options) {
    options = options || {};
    const confirms = [];
    let confirmResult = true;
    const dom = createDom();
    const pages = {};
    const window = {
        NERO: { definePage(name, module) { pages[name] = module; } },
        __BOT_IDENTITY__: { name: 'Bot', avatar: null },
        confirm: (message) => { confirms.push(String(message)); return confirmResult; },
    };
    const sandbox = {
        window, document: dom.document, console, setTimeout, clearTimeout,
        Promise, Object, Array, Math, Date, JSON, Number, String, RegExp, Error,
        TypeError, Set, Map, Symbol, isFinite, parseInt,
    };
    vm.createContext(sandbox);
    ['embed/model.js', 'embed/assets.js', 'embed/store.js', 'embed/validate.js', 'embed/discord-markdown.js', 'embed/preview.js', 'embed/views/rail.js', 'embed/views/inspector.js', 'shop-publisher.js', 'shop-designer.js']
        .forEach(file => vm.runInContext(fs.readFileSync(js(file), 'utf8'), sandbox, { filename: path.basename(file) }));
    const tree = parseTemplate(fs.readFileSync(templatePath, 'utf8'));
    const root = materialize(findById(tree, 'sd-root'), dom.document);
    root.setAttribute('data-auto-preview-ms', '600000'); // parked: not under test here
    root.setAttribute('data-autosave-ms', '600000');
    dom.attach(root);

    // Mutable API state — the UI must reflect it without any page reload.
    const state = {
        products: options.products ? options.products.slice() : [
            product(5, 'Alpha', 1),
            product(7, 'Zulu', null),
        ],
        categories: options.categories ? options.categories.slice() : [
            { id: 1, name: 'Colors', emoji: '🎨', enabled: 1, sort_order: 0, product_count: 1 },
            { id: 2, name: 'Titles', emoji: '🏷️', enabled: 1, sort_order: 1, product_count: 0 },
        ],
    };
    const getCalls = [];
    const mutations = [];   // every POST/DELETE reaching the API layer
    const deferred = [];    // mutation resolvers, in request order
    const ctx = {
        on(target, type, handler) { target.addEventListener(type, handler); },
        fetchJSON(url) {
            getCalls.push(url);
            if (url === '/api/shop-publisher/designs') return Promise.resolve({ success: true, designs: [] });
            if (url === '/api/shop-publisher/catalog') {
                return Promise.resolve({ products: state.products, templates: [] });
            }
            if (url === '/api/shop-publisher/categories') {
                return Promise.resolve({ success: true, categories: state.categories, uncategorized: 0 });
            }
            return Promise.reject(new Error('unexpected GET ' + url));
        },
        // Mutations go through the real requestJSON envelope handling.
        fetch(url, init) {
            const method = (init && init.method) || 'GET';
            const body = init && init.body ? JSON.parse(init.body) : null;
            mutations.push({ url, method, body });
            return new Promise((resolve, reject) => {
                deferred.push({
                    url, method, body,
                    ok(payload) { resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) }); },
                    fail(payload, status) { resolve({ ok: false, status: status || 400, json: () => Promise.resolve(payload) }); },
                    reject,
                });
            });
        },
        isDestroyed() { return false; },
    };
    pages['shop-designer'].init(root, ctx);
    return {
        root, ctx, state, getCalls, mutations, deferred, confirms,
        setConfirm(result) { confirmResult = result; },
    };
}

async function boot(options) {
    const a = bootDesigner(options);
    await tick(); await tick(); await tick();
    return a;
}

function form(a) {
    return {
        name: a.root.querySelector('#sd-category-name'),
        emoji: a.root.querySelector('#sd-category-emoji'),
        enabled: a.root.querySelector('#sd-category-enabled'),
        save: a.root.querySelector('#sd-category-save'),
        cancel: a.root.querySelector('#sd-category-cancel'),
        status: a.root.querySelector('#sd-category-status'),
        list: a.root.querySelector('#sd-category-list'),
        filter: a.root.querySelector('#sd-category'),
    };
}

function click(node) { node.dispatch('click'); }
// Delegated listeners live on the list containers; dispatch there with the
// real target (the DOM stub does not implement event bubbling).
function clickDelegated(container, target) { container.dispatch('click', { target }); }
function changeOn(list, select, value) {
    select.value = value;
    list.dispatch('change', { target: select });
}

function categoryRows(a) {
    return a.root.querySelector('#sd-category-list').children
        .map(n => n.getAttribute('data-category-id'))
        .filter(id => id !== null)
        .join(',');
}

function filterValues(a) {
    return form(a).filter.children.map(o => o.value).join(',');
}

function productSelect(a, id) {
    return a.root.querySelector('#sd-available').querySelectorAll('select')
        .find(s => s.getAttribute('data-product-category') === String(id));
}

function productMeta(a, id) {
    const row = a.root.querySelector('#sd-available').querySelectorAll('li')
        .find(li => li.getAttribute('data-available-id') === String(id));
    const span = row.querySelectorAll('span').find(s => (s.className || '').indexOf('sd-category') !== -1);
    return span ? span.textContent : '';
}

function change(select, value) {
    select.value = value;
    select.dispatch('change', { target: select });
}

async function scenarioCreate() {
    console.log('▶ 1 + 6. Create a category; filter and list update immediately');
    const a = await boot();
    const f = form(a);
    f.name.value = 'Seasonal';
    f.emoji.value = '❄️';
    click(f.save);
    assert(a.mutations.length === 1 && a.mutations[0].method === 'POST' && a.mutations[0].url === '/api/shop-publisher/categories',
        'create sends POST to the existing categories endpoint');
    assert(JSON.stringify(a.mutations[0].body) === JSON.stringify({ name: 'Seasonal', emoji: '❄️', enabled: 1 }),
        'create sends exactly the supported fields (name, emoji, enabled) — no invented fields',
        JSON.stringify(a.mutations[0].body));
    a.deferred.shift().ok({ success: true, category: { id: 3, name: 'Seasonal', emoji: '❄️', enabled: 1, sort_order: 0 } });
    await tick(); await tick();
    assert(f.status.textContent === 'Category created.', 'success is reported only after the server confirms');
    assert(categoryRows(a) === '1,2,3', 'the new category appears in the management list immediately');
    assert(filterValues(a).includes('3') && f.filter.children.map(o => o.textContent).join('|').includes('❄️ Seasonal (0)'),
        'the category filter gains the new category with its count');
    assert(f.name.value === '' && f.save.textContent === 'Create category', 'the form resets to create mode');
}

async function scenarioEdit() {
    console.log('▶ 2. Edit a category: values load, save updates, result reflects');
    const a = await boot();
    const f = form(a);
    const editButton = f.list.querySelectorAll('button').find(b => b.getAttribute('data-category-edit') === '1');
    clickDelegated(f.list, editButton);
    assert(f.name.value === 'Colors' && f.emoji.value === '🎨' && f.enabled.checked === true,
        'Edit loads the current values into the form');
    assert(f.save.textContent === 'Save changes' && f.cancel.hidden === false,
        'the form switches to edit mode with Cancel available');
    f.name.value = 'Colorful';
    click(f.save);
    assert(a.mutations.length === 1 && a.mutations[0].body.id === 1 && a.mutations[0].body.name === 'Colorful',
        'save updates through the existing create-or-update endpoint with the id');
    a.deferred.shift().ok({ success: true, category: { id: 1, name: 'Colorful', emoji: '🎨', enabled: 1, sort_order: 0 } });
    await tick(); await tick();
    assert(f.status.textContent === 'Category updated.', 'update success is reported');
    assert(f.filter.children.map(o => o.textContent).join('|').includes('🎨 Colorful'),
        'the edited name is reflected immediately in the category filter');
    assert(f.save.textContent === 'Create category' && f.cancel.hidden === true, 'the form returns to create mode');
}

async function scenarioDelete() {
    console.log('▶ 3 + 4. Delete with confirmation; products become “No category”');
    const a = await boot();
    const f = form(a);
    // Cancel path: nothing is sent.
    a.setConfirm(false);
    const deleteButton = id => f.list.querySelectorAll('button').find(b => b.getAttribute('data-category-delete') === String(id));
    clickDelegated(f.list, deleteButton(1));
    assert(a.confirms.length === 1 && a.confirms[0].includes('No category') && a.confirms[0].includes('Colors'),
        'the confirmation explains that products become “No category” and names the category');
    assert(a.mutations.length === 0, 'cancelling sends nothing');
    // Confirm path.
    a.setConfirm(true);
    a.confirms.length = 0;
    clickDelegated(f.list, deleteButton(1));
    assert(a.mutations.length === 1 && a.mutations[0].method === 'DELETE' && a.mutations[0].url === '/api/shop-publisher/categories/1',
        'confirming sends DELETE to the existing endpoint');
    a.deferred.shift().ok({ success: true, unlinked_products: 1 });
    await tick(); await tick();
    assert(categoryRows(a) === '2', 'the category disappears from the list immediately');
    assert(!filterValues(a).split(',').includes('1'), 'the category filter is updated (stale selection is dropped)');
    assert(productMeta(a, 5) === 'No category', 'the affected product row shows “No category” at once');
    assert(productSelect(a, 5).value === '', 'the product assignment control resets to “No category”');
    assert(f.status.textContent.includes('No category'), 'the outcome is confirmed to the user');
}

async function scenarioAssign() {
    console.log('▶ 5 + 6. Assign / unassign products; counts update immediately');
    const a = await boot();
    const f = form(a);
    changeOn(a.root.querySelector('#sd-available'), productSelect(a, 7), '1');
    assert(a.mutations.length === 1 && a.mutations[0].url === '/api/shop-publisher/products/category' &&
        JSON.stringify(a.mutations[0].body) === JSON.stringify({ product_id: 7, category_id: 1 }),
        'assign posts to the existing assignment endpoint with the exact body');
    a.deferred.shift().ok({ success: true });
    await tick(); await tick();
    assert(productMeta(a, 7).includes('Category: 🎨'), 'the row reflects the assignment without a reload');
    assert(f.filter.children.map(o => o.textContent).join('|').includes('🎨 Colors (2)'), 'filter counts update immediately');
    // Unassign → category_id: null (the documented unassign contract).
    changeOn(a.root.querySelector('#sd-available'), productSelect(a, 7), '');
    assert(JSON.stringify(a.mutations[1].body) === JSON.stringify({ product_id: 7, category_id: null }),
        'unassign sends category_id null');
    a.deferred.shift().ok({ success: true });
    await tick(); await tick();
    assert(productMeta(a, 7) === 'No category', 'the row shows “No category” after unassign');
    assert(f.filter.children.map(o => o.textContent).join('|').includes('🎨 Colors (1)'), 'counts fall back immediately');
}

async function scenarioFilterAndRoster() {
    console.log('▶ 10 + 11. Category filter and category ops never touch the roster/design');
    const a = await boot();
    const f = form(a);
    // Roster one product and mark an unsaved edit on the design name.
    const add = a.root.querySelector('#sd-available').querySelectorAll('button')
        .find(b => b.getAttribute('data-add-product') === '5');
    click(add);
    const designName = a.root.querySelector('#sd-design-name');
    designName.value = 'My unsaved design';
    const rosterBefore = a.root.querySelector('#sd-roster').children.map(n => n.getAttribute('data-roster-id')).join(',');
    // Filter switching.
    change(f.filter, '1');
    change(f.filter, 'none');
    change(f.filter, '');
    assert(a.root.querySelector('#sd-roster').children.map(n => n.getAttribute('data-roster-id')).join(',') === rosterBefore,
        'switching category filters never changes the product roster');
    // A full category create cycle must leave roster + unsaved design untouched.
    f.name.value = 'Temp';
    click(f.save);
    a.deferred.shift().ok({ success: true, category: { id: 9, name: 'Temp', emoji: '🎫', enabled: 1, sort_order: 0 } });
    await tick(); await tick();
    assert(a.root.querySelector('#sd-roster').children.map(n => n.getAttribute('data-roster-id')).join(',') === rosterBefore,
        'creating a category preserves the current roster');
    assert(designName.value === 'My unsaved design', 'unsaved design edits are preserved during category management');
    assert(!a.mutations.some(m => /designs/.test(m.url)), 'category management never writes designs');
    assert(!a.getCalls.some(u => /designs\/.+\/publish/.test(u)), 'category management never touches publications');
}

async function scenarioErrors() {
    console.log('▶ 8 + 9. Invalid input, server errors, failed requests, retry');
    const a = await boot();
    const f = form(a);
    // Client-side: empty name never reaches the API.
    f.name.value = '   ';
    click(f.save);
    assert(a.mutations.length === 0 && f.status.textContent.includes('non-empty'),
        'an empty name is refused locally with a clear message');
    // Server-side validation error envelope.
    f.name.value = 'x'.repeat(101);
    click(f.save);
    a.deferred.shift().fail({ success: false, error: 'name must be at most 100 characters.', problems: [{ code: 'invalid_name', path: 'name', message: 'name must be at most 100 characters.' }] }, 400);
    await tick(); await tick();
    assert(f.status.textContent.includes('at most 100 characters'), 'server validation problems are shown clearly', f.status.textContent);
    assert(f.save.textContent === 'Create category' && f.save.disabled === false, 'no false success; the form stays usable for retry');
    // Network failure: no false success; retry works.
    f.name.value = 'Retry me';
    click(f.save);
    a.deferred.shift().reject(new Error('network down'));
    await tick(); await tick();
    assert(f.status.textContent.includes('network down'), 'a failed request reports the failure');
    assert(categoryRows(a) === '1,2', 'a failed request never creates anything');
    click(f.save);
    a.deferred.shift().ok({ success: true, category: { id: 4, name: 'Retry me', emoji: '🎫', enabled: 1, sort_order: 0 } });
    await tick(); await tick();
    assert(categoryRows(a) === '1,2,4' && f.status.textContent === 'Category created.', 'retry after a failure works and reports real success');
}

async function scenarioEmptyStates() {
    console.log('▶ 7. Empty category list and empty product catalog render safely');
    const a = await boot({ products: [], categories: [] });
    const f = form(a);
    assert(f.list.children.map(n => n.textContent).join(' ').includes('No categories yet.'),
        'an empty category list shows its empty state');
    assert(filterValues(a) === ',none', 'the filter keeps only All + “No category” without crashing');
    assert(a.root.querySelector('#sd-available').children.map(n => n.textContent).join(' ').includes('No root products'),
        'an empty catalog shows its empty state');
    f.name.value = 'First';
    click(f.save);
    a.deferred.shift().ok({ success: true, category: { id: 1, name: 'First', emoji: '🎫', enabled: 1, sort_order: 0 } });
    await tick(); await tick();
    assert(categoryRows(a) === '1', 'management works normally from the empty state');
}

async function scenarioStaleResponses() {
    console.log('▶ 12. Stale async responses never overwrite newer UI state');
    // (a) A superseded product assignment must not land.
    const a = await boot();
    const availableList = a.root.querySelector('#sd-available');
    changeOn(availableList, productSelect(a, 7), '2');   // request 1 for product 7
    changeOn(availableList, productSelect(a, 7), '1');   // request 2 supersedes it
    assert(a.mutations.length === 2, 'two rapid changes produce two requests');
    a.deferred[0].ok({ success: true }); // OLD response arrives first
    await tick(); await tick();
    assert(productMeta(a, 7) === 'No category', 'the stale assignment response is discarded');
    a.deferred[1].ok({ success: true }); // the newest response applies
    await tick(); await tick();
    assert(productMeta(a, 7).includes('Category: 🎨'), 'the newest assignment wins');
    // (b) A delete in flight supersedes an in-flight edit of the same category.
    const f = form(a);
    clickDelegated(f.list, f.list.querySelectorAll('button').find(b => b.getAttribute('data-category-edit') === '1'));
    f.name.value = 'Renamed';
    click(f.save);                       // save request (cat:1) in flight
    a.setConfirm(true);
    clickDelegated(f.list, f.list.querySelectorAll('button').find(b => b.getAttribute('data-category-delete') === '1')); // delete bumps cat:1
    const saveReq = a.deferred.find(d => d.method === 'POST');
    const deleteReq = a.deferred.find(d => d.method === 'DELETE');
    saveReq.ok({ success: true, category: { id: 1, name: 'Renamed', emoji: '🎨', enabled: 1, sort_order: 0 } }); // stale
    await tick(); await tick();
    assert(!categoryRows(a).includes('Renamed') && f.status.textContent.indexOf('updated') === -1,
        'the stale save response cannot overwrite the newer delete state');
    deleteReq.ok({ success: true, unlinked_products: 0 });
    await tick(); await tick();
    assert(!categoryRows(a).split(',').includes('1'), 'the newest mutation (delete) is the visible truth');
}

(async function () {
    try {
        await scenarioCreate();
        await scenarioEdit();
        await scenarioDelete();
        await scenarioAssign();
        await scenarioFilterAndRoster();
        await scenarioErrors();
        await scenarioEmptyStates();
        await scenarioStaleResponses();
    } catch (error) {
        fail += 1;
        console.log('  FAIL EXCEPTION', error && error.message);
    }
    console.log('\n' + pass + '/' + (pass + fail) + ' checks passed.');
    // Explicit exit: the parked autosave timer would otherwise keep node alive.
    process.exit(fail ? 1 : 0);
})();
