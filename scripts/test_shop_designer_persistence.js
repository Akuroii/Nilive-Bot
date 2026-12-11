#!/usr/bin/env node
'use strict';
// Focused Step 1 coverage: the Designer UI uses only the existing guild-scoped
// shop_designs CRUD contract and persists the complete design snapshot.
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { createDom, createWindow, parseTemplate, findById, materialize } = require('./support/dom_stub.js');
const DESIGNER = require('./support/designer_dom.js');

let pass = 0, fail = 0;
// A promise rejection that escapes the page is a failure of this harness, not noise.
let unhandledRejections = 0;
process.on('unhandledRejection', () => { unhandledRejections += 1; });
function assert(ok, label, detail) {
    if (ok) { pass += 1; console.log('  PASS', label); }
    else { fail += 1; console.log('  FAIL', label, detail || ''); }
}
function json(value) { return JSON.parse(JSON.stringify(value)); }
function canonical(value) {
    if (Array.isArray(value)) return value.map(canonical);
    if (value && typeof value === 'object') {
        const result = {};
        Object.keys(value).sort().forEach(key => { result[key] = canonical(value[key]); });
        return result;
    }
    return value;
}
function equal(a, b) { return JSON.stringify(canonical(a)) === JSON.stringify(canonical(b)); }
function tick() { return new Promise(resolve => setTimeout(resolve, 0)); }
function selectPlaceholder(app, index) {
    return app.root.querySelector('#sd-action-menus').querySelectorAll('input').find(function (input) {
        return input.getAttribute('data-menu-index') === String(index || 0);
    });
}
const rootDir = path.join(__dirname, '..');
const js = (...parts) => path.join(rootDir, 'dashboard', 'static', 'js', ...parts);
const PRODUCTS = [
    { id: 7, name: 'Same display name', type: 'title', price: 10, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: null },
    { id: 2, name: 'Other root', type: 'role', price: 20, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: null },
    { id: 8, name: 'Same display name', type: 'custom', price: 5, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: 7 },
    { id: 10, name: 'Other option', type: 'custom', price: 15, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: 7 },
    { id: 11, name: 'Same display name', type: 'custom', price: 8, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: 2 },
];
const EMBED = { title: 'Persisted offer', description: 'Snapshot text', color: 65280, fields: [{ name: 'Term', value: 'Thirty days', inline: false }] };
const TEMPLATE = { content: 'Saved presentation content', embeds: [EMBED] };

async function setup(options) {
    options = options || {};
    const dom = createDom();
    const window = createWindow();
    let page = null;
    window.confirm = message => {
        options.confirmMessages.push(message);
        return options.confirmAnswers.length ? options.confirmAnswers.shift() : true;
    };
    window.NERO = { definePage(name, module) { if (name !== 'shop-designer') throw Error(name); page = module; } };
    const sandbox = { window, document: dom.document, console, setTimeout, clearTimeout, Promise, Object, Array, Math, Date, JSON, Number, String, RegExp, Error, TypeError, Set, Map, Symbol, isFinite, parseInt };
    vm.createContext(sandbox);
    [js('embed/model.js'), js('embed/assets.js'), js('embed/store.js'), js('embed/validate.js'), js('embed/views/rail.js'), js('embed/views/inspector.js'), js('shop-designer.js')]
        .forEach(file => vm.runInContext(fs.readFileSync(file, 'utf8'), sandbox, { filename: path.basename(file) }));
    const tree = parseTemplate(fs.readFileSync(path.join(rootDir, 'dashboard/templates/manage/shopdesigner.html'), 'utf8'));
    const root = materialize(findById(tree, 'sd-root'), dom.document);
    dom.attach(root);
    const records = json(options.records || []);
    const calls = [];
    let nextId = records.reduce((max, row) => Math.max(max, Number(row.id) || 0), 0) + 1;
    let failNextSave = false;
    let failNextDelete = false;
    let deleteBlocked = false;
    let nextDeleteReply = null;
    let holdNextDelete = false;
    let throwNextDelete = false;
    let heldDeleteRelease = null;
    let holdNextSave = false;
    let heldSaveRelease = null;
    // DELETE answers like the server, as real Response objects, so the page's
    // status and JSON-envelope handling run against the fetch Response API (Node DOM double, not a browser).
    function jsonReply(status, body) {
        return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
    }
    function serveDelete(id) {
        if (failNextDelete) { failNextDelete = false; return Promise.reject(Error('delete rejected')); }
        if (nextDeleteReply) { const reply = nextDeleteReply; nextDeleteReply = null; return Promise.resolve(new Response(reply.body, { status: reply.status })); }
        if (deleteBlocked) return Promise.resolve(jsonReply(409, { success: false, code: 'design_has_publications', error: 'This Design has Publications. Unpublish them first.' }));
        const index = records.findIndex(item => Number(item.id) === id);
        if (index < 0) return Promise.resolve(jsonReply(404, { success: false, error: 'Not found.', problems: [{ code: 'unknown_design', path: 'design_id', message: 'Not found.' }] }));
        records.splice(index, 1);
        return Promise.resolve(jsonReply(200, { success: true }));
    }
    const ctx = {
        on(target, type, handler) { target.addEventListener(type, handler); },
        fetchJSON(url, request) {
            request = request || {};
            const method = request.method || 'GET';
            const body = request.body ? JSON.parse(request.body) : null;
            calls.push({ url, method, body });
            if (url === '/api/shop-publisher/designs' && method === 'GET') {
                if (options.listError) return Promise.reject(Error('design list offline'));
                return Promise.resolve({ success: true, designs: json(records) });
            }
            if (url === '/api/shop-publisher/designs' && method === 'POST') {
                if (failNextSave) { failNextSave = false; return Promise.reject(Error('save rejected')); }
                const id = body.id == null ? nextId++ : Number(body.id);
                const row = { id, name: body.name, source_template_name: body.source_template_name || null, design: json(body.design) };
                const index = records.findIndex(item => Number(item.id) === id);
                if (index < 0) records.push(row); else records[index] = row;
                // The server stores the row before it replies; holdNextSave() delays only the reply.
                const reply = { success: true, design: json(row) };
                if (holdNextSave) { holdNextSave = false; return new Promise((resolve, reject) => { heldSaveRelease = failed => (failed ? reject(Error('HTTP 404')) : resolve(reply)); }); }
                return Promise.resolve(reply);
            }
            if (url === '/api/shop-publisher/catalog') return Promise.resolve({ products: PRODUCTS, templates: ['snapshot-template'] });
            if (url === '/api/shop-publisher/categories') return Promise.resolve({ categories: [] });
            if (url === '/api/embedbuilder/template/snapshot-template') return Promise.resolve({ template: TEMPLATE });
            const optionMatch = url.match(/^\/api\/shop-publisher\/products\/(\d+)\/options$/);
            if (optionMatch) {
                const rootProduct = PRODUCTS.find(product => product.id === Number(optionMatch[1]));
                return Promise.resolve({ success: true, root: rootProduct, options: PRODUCTS.filter(product => product.option_of_id === Number(optionMatch[1])) });
            }
            return Promise.reject(Error('unexpected request ' + method + ' ' + url));
        },
        // Raw fetch, as nav-lifecycle's ctx.fetch: the caller reads the reply body.
        fetch(url, request) {
            request = request || {};
            const method = request.method || 'GET';
            calls.push({ url, method, body: request.body ? JSON.parse(request.body) : null, via: 'fetch' });
            const match = url.match(/^\/api\/shop-publisher\/designs\/(\d+)$/);
            if (match && method === 'DELETE') {
                const id = Number(match[1]);
                if (throwNextDelete) { throwNextDelete = false; throw Error('request could not be built'); }
                if (holdNextDelete) {
                    holdNextDelete = false;
                    return new Promise(resolve => { heldDeleteRelease = () => resolve(serveDelete(id)); });
                }
                return serveDelete(id);
            }
            // Everything else behaves as the real ctx.fetch would: the same routes as fetchJSON,
            // delivered as a Response-like object (ok/status/json) so callers read the body themselves.
            return this.fetchJSON(url, request).then(
                body => ({ ok: true, status: 200, json: () => Promise.resolve(body) }),
                error => { const m = /^HTTP (\d+)$/.exec(error && error.message || ''); return { ok: false, status: m ? Number(m[1]) : 500, json: () => Promise.resolve(null) }; });
        },
        isDestroyed() { return false; },
    };
    // M2 (D5): persistence flows only — park the auto-check debounce; the
    // check pipeline itself is covered by live_ux/actions/preview suites.
    root.setAttribute('data-auto-preview-ms', '600000');
    if (options.autosaveMs != null) root.setAttribute('data-autosave-ms', String(options.autosaveMs));
    page.init(root, ctx);
    const initialDesignStatus = root.querySelector('#sd-design-status').textContent;
    return { dom, window, root, page, sandbox, calls, records, ctx, initialDesignStatus,
        setFailSave() { failNextSave = true; }, setFailDelete() { failNextDelete = true; },
        setDeleteBlocked(on) { deleteBlocked = Boolean(on); },
        setNextDeleteReply(status, body) { nextDeleteReply = { status, body }; },
        setThrowNextDelete() { throwNextDelete = true; },
        holdNextDelete() { holdNextDelete = true; },
        releaseHeldDelete() { const release = heldDeleteRelease; heldDeleteRelease = null; if (release) release(); },
        holdNextSave() { holdNextSave = true; },
        releaseHeldSave(failed) { const release = heldSaveRelease; heldSaveRelease = null; if (release) release(Boolean(failed)); } };
}
function click(container, node) { container.dispatch('click', { target: node }); }
function clickButton(app, selector) {
    const button = app.root.querySelector(selector);
    button.dispatch('click', { target: button });
}
function addProduct(app, id) {
    const list = app.root.querySelector('#sd-available');
    const button = list.querySelectorAll('button').find(node => node.getAttribute('data-add-product') === String(id));
    if (button) click(list, button);
}
// Buttons add through the shared picker, Select Menus through their own menu
// row; DESIGNER.addProduct knows which, and the field editor routes the event
// to the list that actually owns the row.
function addActionProduct(app, id, menuIndex) {
    if (DESIGNER.isSelectMode(app.root)) { DESIGNER.addChoice(app.root, menuIndex || 0, id); return; }
    const select = app.root.querySelector('#sd-action-product');
    select.value = String(id);
    clickButton(app, '#sd-action-add');
}
function setActionField(app, entryIndex, field, value) {
    // Select Menu choices live in their own menu lists, Buttons in the shared
    // list; this is entry order either way.
    const ordered = DESIGNER.allChoices(app.root);
    const row = ordered[entryIndex];
    if (!row) throw Error('no action entry at index ' + entryIndex);
    // `productId` is read by allChoices from the attribute THAT list uses
    // (data-choice-product-id inside a menu, data-action-product-id in the
    // shared Buttons list), so the field lookup works for both.
    DESIGNER.setField(app.root, row.productId, field, value);
}
function switchAction(app, kind) {
    // M1: the UI exposes Buttons | Select Menu plus a per-design choice source;
    // the persisted kind strings (product_select/option_select) are unchanged.
    const select = app.root.querySelector('#sd-action-kind');
    const source = app.root.querySelector('#sd-action-source');
    select.value = kind === 'buttons' ? 'buttons' : 'select_menu';
    select.dispatch('change');
    if (kind !== 'buttons') {
        source.value = kind === 'option_select' ? 'options' : 'products';
        source.dispatch('change');
    }
}
async function save(app) { clickButton(app, '#sd-design-save'); await tick(); await tick(); }
// Response.json() reads its body asynchronously; settle past several macrotasks.
async function settle() { for (let i = 0; i < 10; i += 1) await tick(); }
function lastCall(app, method, url) { return app.calls.filter(call => call.method === method && call.url === url).slice(-1)[0]; }

// Delete while its DELETE is pending: no second request, no UI path that re-enables Delete,
// a newer selection survives a success, refusals and rejected or unexpected replies keep the
// record, and a Save reply that arrives after the delete cannot bring the Design back.
// A save reply belongs to the design it was sent for. While a create is still
// in flight there is no id yet, so no second create may be sent; and a reply
// that lands after another design was loaded must not rebind the editor to the
// old id (the next auto-save would then overwrite it with the loaded content).
async function saveRaceChecks() {
    console.log('\nSave replies that race a create or a Load');
    // Server-side view: ctx.fetch delegates to fetchJSON, which records the request once more.
    const posts = app => app.calls.filter(call => !call.via && call.method === 'POST' && call.url === '/api/shop-publisher/designs');
    const typeName = (app, value) => { const input = app.root.querySelector('#sd-design-name'); input.value = value; input.dispatch('input'); };
    const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

    // 1. Auto-save while the first create is pending: one Design, newest name kept.
    {
        const app = await setup({ confirmMessages: [], confirmAnswers: [], records: [], autosaveMs: 0 });
        await settle();
        app.holdNextSave();
        typeName(app, 'Draft one');
        await wait(5); await settle();
        assert(posts(app).length === 1 && posts(app)[0].body.id == null, 'the first auto-save creates the Design', JSON.stringify(posts(app).map(c => [c.body.id, c.body.name])));
        typeName(app, 'Draft one, renamed');
        await wait(5); await settle();
        assert(posts(app).length === 1, 'no second create is sent while the first create is pending');
        app.releaseHeldSave();
        await wait(5); await settle(); await wait(5); await settle();
        assert(app.records.length === 1, 'exactly one Design exists after the pending create answers', JSON.stringify(app.records.map(r => r.id)));
        assert(app.records[0].name === 'Draft one, renamed' && posts(app).slice(-1)[0].body.id === app.records[0].id,
            'the newer edit is then saved onto the created Design');
        app.page.destroy();
    }

    // 2. Save button while an auto-save create is pending: no duplicate Design.
    {
        const app = await setup({ confirmMessages: [], confirmAnswers: [], records: [], autosaveMs: 0 });
        await settle();
        app.holdNextSave();
        typeName(app, 'Manual race');
        await wait(5); await settle();
        clickButton(app, '#sd-design-save');
        await settle();
        assert(posts(app).length === 1, 'Save sends no second create while a create is pending');
        app.releaseHeldSave();
        await wait(5); await settle();
        assert(app.records.length === 1, 'still exactly one Design');
        app.page.destroy();
    }

    // 3. Load another Design while a save of the first is pending.
    const RECORDS = () => [
        { id: 1, name: 'Alpha', source_template_name: null, design: { presentation: { mode: 'per_product', content: '', embeds: [] }, products: [7], action: { kind: 'buttons', entries: [{ product_id: 7 }] } } },
        { id: 2, name: 'Beta', source_template_name: null, design: { presentation: { mode: 'per_product', content: '', embeds: [] }, products: [2], action: { kind: 'buttons', entries: [{ product_id: 2 }] } } },
    ];
    const pick = (app, id) => { const select = app.root.querySelector('#sd-design-select'); select.value = String(id); select.dispatch('change'); };
    for (const mode of ['auto-save', 'Save button']) {
        const app = await setup({ confirmMessages: [], confirmAnswers: [true, true, true], records: RECORDS(), autosaveMs: mode === 'auto-save' ? 0 : 600000 });
        await settle();
        pick(app, 1); clickButton(app, '#sd-design-load'); await settle();
        app.holdNextSave();
        typeName(app, 'Alpha edited');
        if (mode === 'Save button') clickButton(app, '#sd-design-save');
        await wait(5); await settle();
        assert(posts(app).length === 1 && posts(app)[0].body.id === 1, mode + ': the save of Alpha is pending', JSON.stringify(posts(app).map(c => [c.body.id, c.body.name])));
        pick(app, 2); clickButton(app, '#sd-design-load'); await settle();
        app.releaseHeldSave();
        await wait(5); await settle(); await wait(5); await settle();
        assert(app.root.querySelector('#sd-current-design').textContent === 'Editing saved design #2' &&
            app.root.querySelector('#sd-design-select').value === '2' &&
            app.root.querySelector('#sd-design-name').value === 'Beta',
            mode + ': the late Alpha reply leaves the loaded Beta in the editor', app.root.querySelector('#sd-current-design').textContent);
        const alpha = app.records.find(r => r.id === 1);
        assert(alpha.name === 'Alpha edited' && equal(alpha.design.products, [7]), mode + ': Alpha keeps its own saved content', JSON.stringify(alpha));
        assert(!posts(app).some(call => call.body.id === 1 && call.body.name === 'Beta'), mode + ': Beta content is never sent under Alpha\u2019s id');
        assert(app.root.querySelector('#sd-design-select').children.some(o => o.value === '1' && /Alpha edited/.test(o.textContent)),
            mode + ': the saved list still shows Alpha\u2019s new name');
        typeName(app, 'Beta edited');
        if (mode === 'Save button') clickButton(app, '#sd-design-save');
        await wait(5); await settle();
        const last = posts(app).slice(-1)[0];
        assert(last.body.id === 2 && last.body.name === 'Beta edited', mode + ': the next save goes to Beta');
        app.page.destroy();
    }
}

async function deleteRaceChecks() {
    console.log('\nDelete while a DELETE is pending');
    const RECORDS = () => [
        { id: 1, name: 'Alpha', source_template_name: null, design: { presentation: { mode: 'per_product', content: '', embeds: [] }, products: [7], action: { kind: 'buttons', entries: [{ product_id: 7 }] } } },
        { id: 2, name: 'Beta', source_template_name: null, design: { presentation: { mode: 'per_product', content: '', embeds: [] }, products: [2], action: { kind: 'buttons', entries: [{ product_id: 2 }] } } },
    ];
    const UNCONFIRMED = 'Could not confirm that the Design was deleted. Reload the page to check the saved list.';
    const pick = (app, id) => { const select = app.root.querySelector('#sd-design-select'); select.value = String(id); select.dispatch('change'); };
    const selected = app => app.root.querySelector('#sd-design-select').value;
    const listIds = app => app.root.querySelector('#sd-design-select').children.map(option => option.value).filter(value => value !== '');
    const control = (app, selector) => app.root.querySelector(selector);
    const status = app => app.root.querySelector('#sd-design-status').textContent;
    const deletesOf = (app, id) => app.calls.filter(call => call.method === 'DELETE' && call.url === '/api/shop-publisher/designs/' + id).length;

    // 1. A second Delete while the first is pending sends no second DELETE and asks nothing again.
    {
        const options = { confirmMessages: [], confirmAnswers: [true, true], records: RECORDS() };
        const app = await setup(options);
        await settle();
        pick(app, 1);
        app.holdNextDelete();
        clickButton(app, '#sd-design-delete');
        await settle();
        assert(deletesOf(app, 1) === 1 && control(app, '#sd-design-delete').disabled === true, 'the first DELETE is pending and Delete is disabled');
        clickButton(app, '#sd-design-delete'); // dispatched although disabled: the handler guard must hold
        await settle();
        assert(deletesOf(app, 1) === 1, 'a second Delete while the first is pending sends no second DELETE');
        assert(options.confirmMessages.length === 1, 'a second Delete while the first is pending does not ask for confirmation again');
        app.releaseHeldDelete();
        await settle();
        assert(app.records.length === 1 && app.records[0].id === 2 && status(app) === 'Design deleted.', 'the confirmed DELETE removes Alpha once');
        assert(control(app, '#sd-design-delete').disabled === true && selected(app) === '', 'after the delete, Delete stays disabled with nothing selected');
        app.page.destroy();
    }

    // 2. Choosing another Design, loading it, or saving cannot re-enable Delete while a DELETE is pending.
    {
        const options = { confirmMessages: [], confirmAnswers: [true], records: RECORDS() };
        const app = await setup(options);
        await settle();
        pick(app, 1);
        app.holdNextDelete();
        clickButton(app, '#sd-design-delete');
        await settle();
        assert(control(app, '#sd-design-load').disabled === true, 'Load is disabled for the Design whose DELETE is pending');
        pick(app, 2);
        assert(control(app, '#sd-design-delete').disabled === true, 'choosing another Design does not re-enable Delete while a DELETE is pending');
        assert(control(app, '#sd-design-load').disabled === false, 'Load stays available for the other Design');
        clickButton(app, '#sd-design-load');
        await settle();
        assert(control(app, '#sd-design-delete').disabled === true, 'loading another Design does not re-enable Delete while a DELETE is pending');
        clickButton(app, '#sd-design-save');
        await settle();
        assert(control(app, '#sd-design-delete').disabled === true, 'saving does not re-enable Delete while a DELETE is pending');
        app.releaseHeldDelete();
        await settle();
        assert(app.records.length === 1 && app.records[0].id === 2, 'the held DELETE still removes only Alpha after those interactions');
        app.page.destroy();
    }

    // 3. A successful DELETE keeps a Design that the user selected while it was pending.
    {
        const options = { confirmMessages: [], confirmAnswers: [true], records: RECORDS() };
        const app = await setup(options);
        await settle();
        pick(app, 1);
        app.holdNextDelete();
        clickButton(app, '#sd-design-delete');
        await settle();
        pick(app, 2);
        app.releaseHeldDelete();
        await settle();
        assert(app.records.length === 1 && app.records[0].id === 2, 'the confirmed DELETE removes only the Design it named');
        assert(selected(app) === '2' && listIds(app).join(',') === '2', 'the list drops Alpha and keeps the Design the user chose meanwhile');
        assert(control(app, '#sd-design-delete').disabled === false && status(app) === 'Design deleted.', 'Delete is re-enabled for the Design that is still selected');
        app.page.destroy();
    }

    // 4. Refusals, rejected requests, and unexpected replies keep the record and restore the controls.
    {
        const options = { confirmMessages: [], confirmAnswers: [true, true, true], records: RECORDS() };
        const app = await setup(options);
        await settle();
        pick(app, 1);
        app.setDeleteBlocked(true);
        clickButton(app, '#sd-design-delete');
        await settle();
        assert(app.records.length === 2 && selected(app) === '1' && status(app) === 'This Design has Publications. Unpublish them first.', 'a refused DELETE keeps Alpha selected and shows the server reason');
        assert(control(app, '#sd-design-delete').disabled === false && control(app, '#sd-design-load').disabled === false, 'a refused DELETE re-enables Delete and Load for a retry');
        app.setDeleteBlocked(false);
        app.setFailDelete();
        clickButton(app, '#sd-design-delete');
        await settle();
        assert(app.records.length === 2 && status(app) === UNCONFIRMED && control(app, '#sd-design-delete').disabled === false, 'a rejected DELETE keeps Alpha, says the outcome is unconfirmed, and re-enables Delete');
        app.setNextDeleteReply(200, 'not json');
        clickButton(app, '#sd-design-delete');
        await settle();
        assert(app.records.length === 2 && status(app) === UNCONFIRMED && control(app, '#sd-design-delete').disabled === false, 'a 200 reply without the success envelope is not treated as deleted');
        app.setThrowNextDelete();
        clickButton(app, '#sd-design-delete');
        await settle();
        assert(app.records.length === 2 && status(app) === UNCONFIRMED && control(app, '#sd-design-delete').disabled === false && control(app, '#sd-design-load').disabled === false, 'a request that throws before it is sent is reported as unconfirmed and restores the controls');
        app.page.destroy();
    }

    // 5. A Save reply that arrives after the Delete succeeded cannot bring the Design back.
    {
        const options = { confirmMessages: [], confirmAnswers: [true], records: RECORDS() };
        const app = await setup(options);
        await settle();
        pick(app, 1);
        clickButton(app, '#sd-design-load');
        await settle();
        app.holdNextSave();
        clickButton(app, '#sd-design-save'); // the server stores Alpha; its reply is held
        await settle();
        clickButton(app, '#sd-design-delete');
        await settle();
        assert(app.records.length === 1 && status(app) === 'Design deleted.', 'Alpha is deleted while its Save reply is still held');
        app.releaseHeldSave();
        await settle();
        assert(!listIds(app).includes('1'), 'the late Save reply does not put Alpha back into the list');
        assert(app.root.querySelector('#sd-current-design').textContent === 'New design' && selected(app) === '', 'the late Save reply does not reopen Alpha in the editor');
        assert(control(app, '#sd-design-save').disabled === false, 'Save is re-enabled once its reply has settled');
        app.page.destroy();
    }

    // 6. A Save that fails after the delete does not replace the delete's outcome with its error.
    {
        const options = { confirmMessages: [], confirmAnswers: [true], records: RECORDS() };
        const app = await setup(options);
        await settle();
        pick(app, 1);
        clickButton(app, '#sd-design-load');
        await settle();
        app.holdNextSave();
        clickButton(app, '#sd-design-save');
        await settle();
        clickButton(app, '#sd-design-delete');
        await settle();
        app.releaseHeldSave(true);
        await settle();
        assert(status(app) === 'Design deleted.' && app.root.querySelector('#sd-design-status').classList.contains('sd-error') === false, 'a Save that fails after the delete leaves the delete outcome in place');
        assert(app.records.length === 1 && control(app, '#sd-design-save').disabled === false, 'the failed late Save changes nothing on the server and re-enables Save');
        app.page.destroy();
    }

    assert(unhandledRejections === 0, 'no promise rejection escaped the page during the Delete checks', unhandledRejections);
}

async function purchaseConfirmationChecks() {
    console.log('\nPurchase confirmation setting persistence');
    const options = { confirmMessages: [], confirmAnswers: [true], records: [{
        id: 1, name: 'Confirmed shop', source_template_name: null,
        design: { presentation: { mode: 'frame', content: 'Shop', embeds: [] },
            products: [7], action: { kind: 'buttons', require_confirmation: true,
                entries: [{ product_id: 7, label: 'Buy', emoji: '' }] } },
    }] };
    const app = await setup(options);
    await settle();
    app.root.querySelector('#sd-design-select').value = '1';
    clickButton(app, '#sd-design-load');
    await settle();
    const toggle = app.root.querySelector('#sd-action-require-confirmation');
    assert(toggle && toggle.checked === true, 'Load restores an enabled purchase confirmation');
    await save(app);
    assert(lastCall(app, 'POST', '/api/shop-publisher/designs').body.design.action.require_confirmation === true,
        'Save persists the enabled confirmation on the design action');

    toggle.checked = false;
    toggle.dispatch('change');
    assert(app.root.querySelector('#sd-dirty').hidden === false, 'changing confirmation marks the draft dirty');
    await save(app);
    assert(lastCall(app, 'POST', '/api/shop-publisher/designs').body.design.action.require_confirmation === false,
        'Save persists an explicitly disabled confirmation');

    toggle.checked = true;
    toggle.dispatch('change');
    await save(app);
    assert(app.records[0].design.action.require_confirmation === true,
        'the stored record returns to confirmation enabled');
    clickButton(app, '#sd-design-delete');
    await settle();
    assert(app.root.querySelector('#sd-action-require-confirmation').checked === false,
        'returning to a new design clears the confirmation control');
    assert(unhandledRejections === 0, 'no promise rejection escaped the confirmation checks', unhandledRejections);
    app.page.destroy();
}

async function main() {
    const empty = await setup({ confirmMessages: [], confirmAnswers: [] });
    assert(empty.initialDesignStatus.includes('Loading'), 'saved-design list loading state is shown before the request resolves');
    await tick();
    assert(empty.root.querySelector('#sd-design-empty').hidden === false && empty.root.querySelector('#sd-design-empty').textContent.includes('No saved designs'), 'successful empty list has a distinct empty state');
    empty.page.destroy();

    const failedList = await setup({ listError: true, confirmMessages: [], confirmAnswers: [] });
    await tick();
    assert(failedList.root.querySelector('#sd-design-status').classList.contains('sd-error') && failedList.root.querySelector('#sd-design-status').textContent.includes('offline'), 'list failure is surfaced separately from the empty state');
    assert(failedList.root.querySelector('#sd-design-empty').textContent.includes('could not be loaded'), 'list error does not falsely claim that there are no designs');
    failedList.page.destroy();

    const invalidLegacy = await setup({
        confirmMessages: [], confirmAnswers: [],
        records: [{ id: 90, name: 'Legacy option roster', source_template_name: null,
            design: { presentation: { mode: 'per_product', content: '', embeds: [] },
                products: [7, 8], action: { kind: 'buttons', entries: [{ product_id: 7 }] } } }],
    });
    await tick();
    invalidLegacy.root.querySelector('#sd-design-select').value = '90';
    invalidLegacy.root.querySelector('#sd-design-load').click();
    assert(invalidLegacy.root.querySelector('#sd-roster').children.length === 0 &&
        invalidLegacy.root.querySelector('#sd-design-status').textContent.includes('Only root products'),
        'Load rejects a legacy snapshot that contains an option row in products[]');
    invalidLegacy.page.destroy();

    const options = { confirmMessages: [], confirmAnswers: [] };
    const app = await setup(options);
    await tick();
    addProduct(app, 7); addProduct(app, 2);
    app.root.querySelector('#sd-template').value = 'snapshot-template';
    app.root.querySelector('#sd-template').dispatch('change');
    await tick();
    app.root.querySelector('#sd-mode').value = 'frame';
    app.root.querySelector('#sd-mode').dispatch('change');
    addActionProduct(app, 7);
    setActionField(app, 0, 'label', 'Buy {{product.name}}');
    setActionField(app, 0, 'emoji', '🛍️');
    const name = app.root.querySelector('#sd-design-name');
    name.value = 'Complete shop'; name.dispatch('input');
    assert(app.root.querySelector('#sd-dirty').hidden === false, 'first content/name edits transition a new design to dirty');

    const model = app.sandbox.window.NERO.embed.model;
    const expectedPresentation = json(model.toDiscordPayload(model.normalizeDocument(model.fromApiDocument(TEMPLATE.content, TEMPLATE.embeds, {}))));
    expectedPresentation.mode = 'frame';
    await save(app);
    const createCall = lastCall(app, 'POST', '/api/shop-publisher/designs');
    assert(createCall && createCall.body.id === undefined && createCall.body.name === 'Complete shop', 'Save creates through the existing designs POST without an id');
    assert(createCall && createCall.body.source_template_name === 'snapshot-template', 'saved snapshot carries only the existing template provenance field');
    assert(createCall && equal(Object.keys(createCall.body.design).sort(), ['action', 'presentation', 'products']), 'POST contains exactly the complete existing design contract');
    assert(createCall && equal(createCall.body.design.products, [7, 2]), 'root products persist as the ordered product-ID array');
    assert(createCall && equal(createCall.body.design.presentation, expectedPresentation), 'presentation persists as the full normalized content/embed/mode snapshot');
    assert(createCall && equal(createCall.body.design.action, { kind: 'buttons', entries: [{ product_id: 7, label: 'Buy {{product.name}}', emoji: '🛍️' }] }), 'Buttons round-trip ordered IDs, label, and emoji without adding Select-only fields');
    assert(app.root.querySelector('#sd-dirty').hidden === true && app.root.querySelector('#sd-design-select').value === '1', 'successful create clears dirty state and selects the saved record');

    app.root.querySelector('#sd-design-load').click();
    await tick();
    assert(app.root.querySelector('#sd-mode').value === 'frame' && app.root.querySelector('#sd-embed-inspector').querySelectorAll('textarea')[0].value === TEMPLATE.content, 'Load restores the saved presentation through the existing Embed Builder inspector');
    assert(app.root.querySelector('#sd-action-entries').children.length === 1 && app.root.querySelector('#sd-action-entries').children[0].getAttribute('data-action-product-id') === '7', 'Load restores the saved Buttons mapping by product ID');
    assert(app.root.querySelector('#sd-roster').children.map(node => Number(node.getAttribute('data-roster-id'))).join(',') === '7,2', 'Load restores the root-only products[] roster without adding option rows');
    assert(app.root.querySelector('#sd-dirty').hidden === true, 'loading a saved snapshot establishes a clean baseline');

    // Exercise full overwrite with Product Select and force one failed write;
    // failure must leave both the server snapshot and dirty draft untouched.
    switchAction(app, 'product_select');
    addActionProduct(app, 2);
    setActionField(app, 0, 'description', 'First root');
    setActionField(app, 1, 'label', 'Second root');
    setActionField(app, 1, 'description', 'Second choice');
    setActionField(app, 1, 'emoji', '⭐');
    let placeholder = selectPlaceholder(app, 0);
    placeholder.value = 'Choose a product'; app.root.querySelector('#sd-action-menus').dispatch('input', { target: placeholder });
    assert(app.root.querySelector('#sd-dirty').hidden === false, 'editing a loaded record marks it dirty');
    const oldSnapshot = json(app.records[0].design);
    app.setFailSave();
    await save(app);
    assert(app.root.querySelector('#sd-design-status').classList.contains('sd-error') && app.root.querySelector('#sd-dirty').hidden === false, 'Save failure is visible and does not clear dirty state');
    assert(equal(app.records[0].design, oldSnapshot), 'failed full overwrite leaves the stored record unchanged');
    await save(app);
    const selectCall = lastCall(app, 'POST', '/api/shop-publisher/designs');
    assert(selectCall.body.id === 1, 'Save of a loaded record uses the existing id for full overwrite');
    // Each Select Menu owns its placeholder, and each choice names its menu —
    // the shape the server already publishes for product_select.
    assert(equal(selectCall.body.design.action, {
        kind: 'product_select', entries: [
            { product_id: 7, label: 'Buy {{product.name}}', emoji: '🛍️', description: 'First root', menu_index: 0 },
            { product_id: 2, label: 'Second root', emoji: '⭐', description: 'Second choice', menu_index: 0 },
        ],
        menus: [{ placeholder: 'Choose a product' }],
    }), 'Product Select full-overwrite persists each menu placeholder and ordered entry presentation fields', JSON.stringify(selectCall.body.design.action));
    assert(app.root.querySelector('#sd-dirty').hidden === true, 'successful full overwrite returns to clean state');
    assert(app.root.querySelector('#sd-action-kind').value === 'select_menu' && app.root.querySelector('#sd-action-source').value === 'products', 'UI maps the stored product_select kind to Select Menu + Products in this design');

    // Option Select saves only direct option IDs; root context is restored from
    // shop_items.option_of_id in catalog data and is never inferred by name.
    switchAction(app, 'option_select');
    const rootSelect = app.root.querySelector('#sd-action-option-root');
    rootSelect.value = '7'; rootSelect.dispatch('change');
    await tick();
    addActionProduct(app, 8); addActionProduct(app, 10);
    setActionField(app, 0, 'label', 'One month');
    setActionField(app, 0, 'description', 'Short term');
    setActionField(app, 0, 'emoji', '📅');
    setActionField(app, 1, 'label', 'Long term');
    placeholder = selectPlaceholder(app, 0);
    placeholder.value = 'Choose a term'; app.root.querySelector('#sd-action-menus').dispatch('input', { target: placeholder });
    await save(app);
    const optionCall = lastCall(app, 'POST', '/api/shop-publisher/designs');
    assert(equal(optionCall.body.design.products, [7, 2]) && optionCall.body.design.action.kind === 'option_select', 'Option Select keeps root products separate from its action choices');
    assert(app.root.querySelector('#sd-action-kind').value === 'select_menu' && app.root.querySelector('#sd-action-source').value === 'options', 'UI maps the stored option_select kind to Select Menu + Options of one root');
    assert(equal(optionCall.body.design.action.entries.map(entry => entry.product_id), [8, 10]), 'Option Select persists only the ordered direct-option IDs');
    assert(optionCall.body.design.action.menus[0].placeholder === 'Choose a term' && optionCall.body.design.action.entries[0].description === 'Short term', 'Option Select preserves its menu placeholder, descriptions, labels, and emoji');
    assert(optionCall.body.design.action.menus[0].option_of_id === 7, 'Option Select persists the chosen root with its menu so a root with zero choices still reloads');
    app.root.querySelector('#sd-design-load').click();
    await tick(); await tick();
    assert(app.root.querySelector('#sd-action-option-root').value === '7', 'Option Select root context is restored via option_of_id despite duplicate product names');
    assert(DESIGNER.entryIds(app.root).join(',') === '8,10', 'Option Select Load retains direct-option entry IDs and ordering');
    assert(app.root.querySelector('#sd-roster').children.map(node => Number(node.getAttribute('data-roster-id'))).join(',') === '7,2', 'Option Select Load keeps its direct options in action.entries, not products[]');
    assert(app.root.querySelector('#sd-dirty').hidden === true, 'Option Select load is clean after direct-family restoration');

    // Browser unload and HTMX in-page navigation guards; the decline branch
    // cancels navigation while the confirmed branch allows it.
    placeholder = selectPlaceholder(app, 0);
    placeholder.value = 'Unsaved placeholder'; app.root.querySelector('#sd-action-menus').dispatch('input', { target: placeholder });
    let unloadPrevented = false;
    const unloadEvent = { preventDefault() { unloadPrevented = true; }, returnValue: undefined };
    app.window.listeners.filter(item => item.type === 'beforeunload').forEach(item => item.handler(unloadEvent));
    assert(unloadPrevented && unloadEvent.returnValue === '', 'dirty draft activates the browser beforeunload guard');
    options.confirmAnswers.push(false);
    const declinedEvent = { detail: {}, prevented: false, stopped: false,
        preventDefault() { this.prevented = true; }, stopImmediatePropagation() { this.stopped = true; } };
    app.dom.document.dispatch('htmx:beforeSwap', declinedEvent);
    assert(declinedEvent.prevented && declinedEvent.stopped && declinedEvent.detail.shouldSwap === false, 'declining HTMX navigation cancels the swap before nav-lifecycle teardown');
    assert(app.root.querySelector('#sd-dirty').hidden === false, 'declined navigation preserves the unsaved draft');

    // Load is destructive only when dirty; both declined and confirmed paths
    // are exercised, followed by Delete decline, failure, and success.
    options.confirmAnswers.push(false);
    clickButton(app, '#sd-design-load');
    assert(app.root.querySelector('#sd-design-status').textContent.includes('cancelled') && app.root.querySelector('#sd-dirty').hidden === false, 'declining destructive Load keeps the current draft');
    options.confirmAnswers.push(true);
    clickButton(app, '#sd-design-load');
    await tick(); await tick();
    assert(app.root.querySelector('#sd-dirty').hidden === true && selectPlaceholder(app, 0).value === 'Choose a term', 'confirmed Load discards draft edits and restores the saved record');

    options.confirmAnswers.push(false);
    clickButton(app, '#sd-design-delete');
    assert(app.records.length === 1 && app.root.querySelector('#sd-design-status').textContent.includes('cancelled'), 'declining Delete leaves the stored design intact');
    options.confirmAnswers.push(true);
    app.setFailDelete();
    clickButton(app, '#sd-design-delete');
    await settle();
    assert(app.records.length === 1 && app.root.querySelector('#sd-design-status').classList.contains('sd-error'), 'Delete mutation failure is surfaced without dropping the saved record');

    // A server refusal shows the server's own reason (not a bare HTTP code) and keeps the record.
    options.confirmAnswers.push(true);
    app.setDeleteBlocked(true);
    clickButton(app, '#sd-design-delete');
    await settle();
    const blockedStatus = app.root.querySelector('#sd-design-status');
    assert(app.records.length === 1 && blockedStatus.classList.contains('sd-error') && blockedStatus.textContent === 'This Design has Publications. Unpublish them first.', 'a Publication-blocked Delete shows the server reason and keeps the saved record');
    assert(app.root.querySelector('#sd-design-select').value === '1' && app.root.querySelector('#sd-design-delete').disabled === false, 'the blocked Design stays selected and Delete is re-enabled for a retry');
    app.setDeleteBlocked(false);

    // A non-JSON server failure is reported by its status, never as success.
    options.confirmAnswers.push(true);
    app.setNextDeleteReply(500, '<!doctype html><title>Server error</title>');
    clickButton(app, '#sd-design-delete');
    await settle();
    assert(app.records.length === 1 && app.root.querySelector('#sd-design-status').textContent === 'Design could not be deleted (HTTP 500).', 'a non-JSON server failure is reported by status and keeps the saved record');

    // The record is removed only once the server confirms; right after the click, Delete is disabled while the request is in flight.
    options.confirmAnswers.push(true);
    app.holdNextDelete();
    clickButton(app, '#sd-design-delete');
    await settle();
    assert(app.records.length === 1 && app.root.querySelector('#sd-design-status').textContent === 'Deleting saved design…' && app.root.querySelector('#sd-design-delete').disabled === true, 'while DELETE is in flight the saved record stays and Delete stays disabled');
    app.releaseHeldDelete();
    await settle();
    assert(app.records.length === 0 && app.root.querySelector('#sd-design-status').textContent === 'Design deleted.', 'confirmed Delete removes the record through the existing ID endpoint');
    assert(app.root.querySelector('#sd-current-design').textContent === 'New design' && app.root.querySelector('#sd-dirty').hidden === true, 'deleting the active record returns the shell to a clean new design');

    const newName = app.root.querySelector('#sd-design-name');
    newName.value = 'Unsaved before navigation'; newName.dispatch('input');
    options.confirmAnswers.push(true);
    const acceptedEvent = { detail: {}, prevented: false, preventDefault() { this.prevented = true; } };
    app.dom.document.dispatch('htmx:beforeSwap', acceptedEvent);
    assert(!acceptedEvent.prevented, 'confirmed HTMX navigation is allowed');
    assert(app.calls.some(call => call.method === 'DELETE' && call.url === '/api/shop-publisher/designs/1'), 'Delete uses only the existing saved-design ID endpoint');
    assert(!app.calls.some(call => /\/publish(?:\/|$)|\/purchase(?:\/|$)|shop_buy/.test(call.url)), 'persistence integration adds no Publication or purchase calls');
    app.page.destroy();

    await purchaseConfirmationChecks();
    await deleteRaceChecks();
    await saveRaceChecks();

    console.log('\n' + pass + '/' + (pass + fail) + ' checks passed.');
    if (fail) process.exitCode = 1;
}
main().catch(error => { console.error(error); process.exitCode = 1; });
