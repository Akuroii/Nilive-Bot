#!/usr/bin/env node
'use strict';
// ═══════════════════════════════════════════════════════════════
// Publication-list reload regression harness (the reported production bug):
//
//   Reopening/reloading the Shop Designer left the Publish panel stuck on
//   "Waiting for this design's publication list to load." with Publish
//   permanently disabled, although the API answered normally and the same
//   design published fine before the update.
//
// Root cause under test: the saved-design list PRESELECTS the last edited
// design on boot, and that programmatic selection must be announced to the
// publications module as a real `change` event. Without the announcement the
// publication list is never requested for the preselected design, so its
// state never leaves `idle`, the checklist keeps the "Waiting…" line, and the
// Publish gate never opens.
//
// The harness drives the REAL shopdesigner.html template, the REAL
// shop-publications.js and the REAL shop-designer.js in ONE sandbox (the
// order the page's data-page-script list loads them); only HTTP is faked.
// No production file is stubbed, so a regression in the selection
// announcement, the list state machine, or the Publish gate fails here.
//
// Required regression matrix:
//   1  existing saved design, no previous publications → empty list = loaded
//   2  existing saved design, one or more publications  → rows render, loaded
//   3  list request failure + subsequent retry          → failed, never a hang
//   4  reopening/reloading the editor                   → preselect still loads
//   5  switching designs while requests are pending     → stale reply ignored
//   6  correct Publish availability after successful loading
//   7  duplicate-published protection remains effective
//   8  existing 20-choice Select Menu design intact and publishable
//
// Run:  node scripts/test_shop_publication_list_reload.js
// ═══════════════════════════════════════════════════════════════
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { createDom, parseTemplate, findById, materialize } = require('./support/dom_stub.js');
const DESIGNER = require('./support/designer_dom.js');

let pass = 0, fail = 0;
// A promise rejection that escapes the page is a harness failure, not noise.
let unhandledRejections = 0;
process.on('unhandledRejection', () => { unhandledRejections += 1; });
function assert(ok, label, detail) {
    if (ok) { pass += 1; console.log('  PASS', label); }
    else { fail += 1; console.log('  FAIL', label, detail === undefined ? '' : detail); }
}
const tick = () => new Promise(resolve => setTimeout(resolve, 0));
async function settle() { for (let i = 0; i < 12; i += 1) await tick(); }

const rootDir = path.join(__dirname, '..');
const js = (...parts) => path.join(rootDir, 'dashboard', 'static', 'js', ...parts);
const templatePath = path.join(rootDir, 'dashboard/templates/manage/shopdesigner.html');

// Realistic 19-digit Discord snowflakes (above 2^53): exact strings only.
const CHANNEL_A = '1111111111111111111';
const CHANNEL_B = '2222222222222222222';
const WAITING_TEXT = 'Waiting for this design’s publication list to load.';
const LOADED_TEXT = 'The publication list for this design is loaded.';
const FAILED_TEXT = 'The publication list could not load';

// A root product with 20 colour options — the reported "20 choices in one
// Select Menu" saved design — plus a second root and a simple design.
const ROOT = { id: 500, name: 'Colour', type: 'color', price: 0, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: null };
const COLORS = Array.from({ length: 20 }, (_, index) => ({
    id: 600 + index, name: 'Colour ' + String(index + 1).padStart(2, '0'), type: 'color',
    price: (index + 1) * 10, price_diamonds: null, enabled: 1, current_stock: null,
    max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: 500,
}));
const CATALOG = [ROOT].concat(COLORS);

function seedDesigns() {
    return [{
        id: 1, name: 'Twenty colours', source_template_name: null,
        design: {
            presentation: { mode: 'frame', content: 'Colour shop', embeds: [] },
            products: [500],
            action: {
                kind: 'option_select',
                // menu_index travels with every Select Menu choice the UI
                // saves, so the stored snapshot round-trips byte-identically.
                entries: COLORS.map(option => ({
                    product_id: option.id, label: option.name, menu_index: 0,
                })),
                menus: [{ placeholder: 'Choose a colour', option_of_id: 500 }],
            },
        },
    }, {
        id: 2, name: 'Simple buttons', source_template_name: null,
        design: {
            presentation: { mode: 'frame', content: 'Simple shop', embeds: [] },
            products: [],
            action: { kind: 'buttons', entries: [] },
        },
    }];
}

function publicationRow(id, designId, channelId, messageId) {
    return {
        id, design_id: designId,
        // The JSON number arrives rounded in a browser; channel_id_text is the
        // exact decimal string the duplicate guard matches on.
        channel_id: Number(channelId), channel_id_text: channelId,
        message_id: messageId, status: 'published', last_error: null,
        created_at: 'now', updated_at: 'now', last_published_at: 'now',
    };
}

// ── One full page boot: real template + both real modules, faked HTTP ──────
function bootPage(options) {
    options = options || {};
    const dom = createDom();
    const pages = {};
    const confirms = [];
    let confirmResult = options.confirmResult !== false;
    const listRequests = [];
    const publishPosts = [];
    const readinessReads = [];
    const designerCalls = [];

    const storage = {
        _s: Object.assign({}, options.storage || {}),
        getItem(key) { return this._s[key] === undefined ? null : this._s[key]; },
        setItem(key, value) { this._s[key] = String(value); },
        removeItem(key) { delete this._s[key]; },
    };

    const win = {
        NERO: { definePage(name, module) { pages[name] = module; } },
        __BOT_IDENTITY__: { name: 'Test Bot', avatar: null },
        __CSRF_TOKEN__: 'csrf',
        confirm(message) { confirms.push(String(message)); return confirmResult; },
        localStorage: storage,
    };

    // The transport shop-publications.js uses (bare `fetch` in its sandbox).
    // The list route is deferred per request so the harness can hold, fail,
    // and out-of-order resolve replies; readiness is answered inline because
    // it is independent of the list state machine under test.
    win.fetch = function (url, init) {
        const u = String(url);
        const method = ((init && init.method) || 'GET').toUpperCase();
        if (/\/shop-publisher\/designs\/\d+\/readiness(?:\?|$)/.test(u) && method === 'GET') {
            readinessReads.push(u);
            return Promise.resolve({
                ok: true, status: 200,
                json: () => Promise.resolve({ success: true, ready: true, blocking_errors: [] }),
            });
        }
        if (/\/shop-publisher\/designs\/\d+\/publications$/.test(u) && method === 'GET') {
            const match = /\/designs\/(\d+)\/publications$/.exec(u);
            return new Promise((resolve, reject) => {
                const entry = {
                    url: u, designId: Number(match[1]), done: false,
                    resolve(body, ok = true, status = 200) {
                        entry.done = true;
                        resolve({ ok, status, json: () => Promise.resolve(body) });
                    },
                    reject(error) { entry.done = true; reject(error); },
                };
                listRequests.push(entry);
            });
        }
        if (/\/shop-publisher\/publications\/publish$/.test(u) && method === 'POST') {
            const body = init && init.body ? JSON.parse(init.body) : null;
            publishPosts.push({ url: u, body });
            return Promise.resolve({
                ok: true, status: 201,
                json: () => Promise.resolve({
                    success: true,
                    publication: {
                        id: 900 + publishPosts.length,
                        design_id: body && body.design_id,
                        channel_id: body ? Number(body.channel_id) : null,
                        message_id: 900000 + publishPosts.length,
                        status: 'published',
                    },
                    warnings: [],
                }),
            });
        }
        if (/\/api\/guild\/channels$/.test(u)) {
            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ results: [] }) });
        }
        return Promise.reject(new Error('unexpected page fetch ' + method + ' ' + u));
    };

    const sandbox = {
        window: win, document: dom.document, fetch: win.fetch,
        console, setTimeout, clearTimeout, Promise, Object, Array, Math, Date, JSON,
        Number, String, RegExp, Error, TypeError, Set, Map, Symbol, isFinite, parseInt,
    };
    vm.createContext(sandbox);

    // Real template first so shop-publications.js's immediate boot() binds to
    // the same root the designer drives — exactly the page's load order.
    const tree = parseTemplate(fs.readFileSync(templatePath, 'utf8'));
    const root = materialize(findById(tree, 'sd-root'), dom.document);
    root.setAttribute('data-auto-preview-ms', '600000'); // parked: not under test
    root.setAttribute('data-autosave-ms', '600000');
    dom.attach(root);

    ['embed/model.js', 'embed/assets.js', 'embed/store.js', 'embed/validate.js',
     'embed/discord-markdown.js', 'embed/preview.js', 'embed/views/rail.js',
     'embed/views/inspector.js', 'shop-publisher.js', 'shop-publications.js',
     'shop-designer.js']
        .forEach(file => vm.runInContext(fs.readFileSync(js(file), 'utf8'), sandbox,
            { filename: path.basename(file) }));

    const state = { designs: (options.designs || seedDesigns()).map(row => JSON.parse(JSON.stringify(row))) };
    let nextId = state.designs.reduce((max, row) => Math.max(max, Number(row.id) || 0), 0) + 1;

    const ctx = {
        on(target, type, handler) { if (target) target.addEventListener(type, handler); },
        fetchJSON(url, request) {
            request = request || {};
            const method = request.method || 'GET';
            const body = request.body ? JSON.parse(request.body) : null;
            designerCalls.push({ url, method, body });
            if (url === '/api/shop-publisher/designs' && method === 'GET') {
                return Promise.resolve({
                    success: true,
                    designs: state.designs.map(row => Object.assign({}, row, { draft_problems: [] })),
                });
            }
            if (url === '/api/shop-publisher/designs' && method === 'POST') {
                const id = body.id == null ? nextId++ : Number(body.id);
                const row = {
                    id, name: body.name,
                    source_template_name: body.source_template_name || null,
                    design: JSON.parse(JSON.stringify(body.design)),
                };
                const index = state.designs.findIndex(item => Number(item.id) === id);
                if (index < 0) state.designs.push(row); else state.designs[index] = row;
                return Promise.resolve({
                    success: true, design: JSON.parse(JSON.stringify(row)), draft_problems: [],
                });
            }
            if (url === '/api/shop-publisher/catalog') {
                return Promise.resolve({ products: CATALOG, templates: [] });
            }
            if (url === '/api/shop-publisher/categories') return Promise.resolve({ categories: [] });
            const optionsMatch = url.match(/^\/api\/shop-publisher\/products\/(\d+)\/options$/);
            if (optionsMatch) {
                const rootId = Number(optionsMatch[1]);
                return Promise.resolve({
                    success: true,
                    root: CATALOG.find(product => product.id === rootId) || null,
                    options: CATALOG.filter(product => product.option_of_id === rootId),
                });
            }
            if (url === '/api/shop-publisher/preview') {
                return Promise.resolve({
                    success: true,
                    preview: {
                        mode: 'frame', content: 'Colour shop', embeds: [], warnings: [],
                        tokens: { values: {}, used: [] },
                        action: { kind: (body && body.action && body.action.kind) || 'buttons', entries: [] },
                    },
                });
            }
            if (/^\/api\/embedbuilder\/template\//.test(url)) {
                return Promise.resolve({ template: { content: '', embeds: [] } });
            }
            return Promise.reject(new Error('unexpected request ' + method + ' ' + url));
        },
        isDestroyed() { return false; },
    };

    pages['shop-designer'].init(root, ctx);

    const page = {
        root, storage, confirms, listRequests, publishPosts, readinessReads, designerCalls, state,
        setConfirm(result) { confirmResult = result; },
        select() { return root.querySelector('#sd-design-select'); },
        publishButton() { return root.querySelector('#sd-publication-publish'); },
        channelInput() { return root.querySelector('#sd-publication-channel'); },
        status() { return root.querySelector('#sd-publication-status'); },
        checklist() {
            const list = root.querySelector('#sd-readiness');
            return (list.children || []).map(item => item.textContent).join('\n');
        },
        listChildren() { return root.querySelector('#sd-publication-list').children.slice(); },
        pendingList(designId) {
            return listRequests.filter(entry => !entry.done && entry.designId === designId).pop() || null;
        },
        destroy() { if (pages['shop-designer'].destroy) pages['shop-designer'].destroy(); },
    };
    return page;
}

function chooseDesign(page, id) {
    const select = page.select();
    select.value = String(id);
    select.dispatch('change');
}

function setChannel(page, value) {
    const channel = page.channelInput();
    channel.value = value;
    channel.dispatch('input');
}

// ── 1 + 4 + 6: reopening/reloading the editor ───────────────────────────────
// The remembered last design is preselected on boot WITHOUT the user touching
// the select. That programmatic selection must reach the publications module:
// the list request has to go out, an EMPTY list must count as loaded, and the
// Publish button must open. Before the fix no list request was ever issued
// for the preselected design and the checklist stayed on "Waiting…".
async function scenarioReloadPreselect() {
    console.log('▶ Reopening/reloading the editor: preselected design loads its publication list');
    const page = bootPage({ storage: { 'nero.shopDesigner.lastDesignId': '1' } });
    await settle();

    const select = page.select();
    assert(select.value === '1',
        'the last edited design is preselected in the list', select.value);
    assert(String(page.root.querySelector('#sd-design-status').textContent).indexOf('press Load') !== -1,
        'the page still says the design has to be opened with Load, not that it is open');
    assert(DESIGNER.entryIds(page.root).length === 0,
        'preselecting loads nothing into the draft');

    const listForPreselected = page.listRequests.filter(entry => entry.designId === 1);
    assert(listForPreselected.length === 1,
        'the preselected design’s publication list is requested exactly once',
        JSON.stringify(page.listRequests.map(entry => entry.url)));
    assert(page.publishButton().disabled === true,
        'Publish stays disabled while that list request is in flight');
    assert(page.readinessReads.some(url => /\/designs\/1\/readiness/.test(url)),
        'server readiness is re-read for the preselected design');

    // 1 — a successfully returned EMPTY list counts as loaded, not loading.
    const request = page.pendingList(1);
    if (request) request.resolve({ success: true, publications: [] });
    await settle();

    const checklist = page.checklist();
    assert(checklist.indexOf(LOADED_TEXT) !== -1,
        'an empty publication list counts as LOADED in the checklist', checklist);
    assert(checklist.indexOf(WAITING_TEXT) === -1,
        'the "Waiting for this design’s publication list to load." line is gone', checklist);
    // 6 — successful loading restores the Publish control.
    assert(page.publishButton().disabled === false,
        'Publish becomes available after the successful empty-list load');
    assert(checklist.indexOf('publish-ready') !== -1 || checklist.indexOf('readiness') !== -1,
        'the readiness checklist describes the selected design, not an empty selection');

    // 2 — a populated list renders its rows and stays loaded.
    chooseDesign(page, 2);
    const request2 = page.pendingList(2);
    assert(request2 !== null && page.publishButton().disabled === true,
        'switching designs disables Publish while the new list loads');
    if (request2) {
        request2.resolve({ success: true, publications: [
            publicationRow(41, 2, CHANNEL_B, 700001),
        ] });
    }
    await settle();
    const rows = page.listChildren();
    assert(rows.length === 1 && String(rows[0]._text).indexOf('700001') !== -1,
        'a populated publication list renders its rows for the selected design',
        JSON.stringify(rows.map(row => row._text)));
    assert(page.publishButton().disabled === false,
        'Publish is available after a populated list loads');
    assert(page.checklist().indexOf(LOADED_TEXT) !== -1,
        'the checklist reports the populated list as loaded');

    page.destroy();
}

// ── 3: failure is a recoverable state with a retry path, never a hang ──────
async function scenarioFailureAndRetry() {
    console.log('▶ Publication-list failure: recoverable state, then a successful retry');
    const page = bootPage({ storage: { 'nero.shopDesigner.lastDesignId': '1' } });
    await settle();
    if (page.pendingList(1)) page.pendingList(1).resolve({ success: true, publications: [] });
    await settle();

    chooseDesign(page, 2);
    const failing = page.pendingList(2);
    assert(failing !== null, 'the switched design issues its own list request');
    if (failing) failing.resolve({ success: false, error: 'Publication list unavailable.' });
    await settle();

    assert(page.publishButton().disabled === true,
        'a failed list request keeps Publish disabled');
    assert(page.status().textContent === 'Publication list unavailable.',
        'the server’s failure reason is surfaced', page.status().textContent);
    const failedChecklist = page.checklist();
    assert(failedChecklist.indexOf(FAILED_TEXT) !== -1,
        'the checklist shows a FAILED state, not an infinite loading state', failedChecklist);
    assert(failedChecklist.indexOf(WAITING_TEXT) === -1,
        'a failure never masquerades as the loading state');

    // Retry path: reselecting the design re-issues the request.
    chooseDesign(page, 1);
    if (page.pendingList(1)) page.pendingList(1).resolve({ success: true, publications: [] });
    await settle();
    chooseDesign(page, 2);
    const retry = page.pendingList(2);
    assert(retry !== null, 'reselecting after a failure retries the list request');
    if (retry) retry.resolve({ success: true, publications: [publicationRow(42, 2, CHANNEL_B, 700002)] });
    await settle();
    assert(page.publishButton().disabled === false &&
        page.checklist().indexOf(LOADED_TEXT) !== -1,
        'a successful retry restores the loaded state and Publish',
        page.checklist());

    page.destroy();
}

// ── 5: switching designs while requests are pending ────────────────────────
async function scenarioPendingSwitchRace() {
    console.log('▶ Switching designs while a list request is pending');
    const page = bootPage({ storage: { 'nero.shopDesigner.lastDesignId': '1' } });
    await settle();
    const first = page.pendingList(1);
    assert(first !== null, 'design 1’s list request is pending on boot');

    chooseDesign(page, 2);
    const second = page.pendingList(2);
    assert(second !== null && second !== first,
        'switching to design 2 issues a second, separate list request');
    assert(page.publishButton().disabled === true,
        'Publish stays disabled while the newer design loads');

    // The NEWER design answers first…
    if (second) second.resolve({ success: true, publications: [publicationRow(43, 2, CHANNEL_B, 700003)] });
    await settle();
    assert(page.publishButton().disabled === false &&
        page.checklist().indexOf(LOADED_TEXT) !== -1,
        'the newer design reaches the loaded state');

    // …then the OLDER design’s reply arrives. It must change nothing.
    page.status().textContent = 'sentinel';
    if (first) first.resolve({ success: true, publications: [publicationRow(44, 1, CHANNEL_A, 700004)] });
    await settle();
    const rows = page.listChildren();
    assert(rows.length === 1 && String(rows[0]._text).indexOf('700004') === -1,
        'the stale design-1 response never overwrites design 2’s list',
        JSON.stringify(rows.map(row => row._text)));
    assert(page.status().textContent === 'sentinel',
        'the stale response writes no status into the newer design’s context',
        page.status().textContent);
    assert(page.publishButton().disabled === false &&
        page.checklist().indexOf(LOADED_TEXT) !== -1,
        'the newer design keeps its loaded Publish controls');

    page.destroy();
}

// ── 7: duplicate-published protection stays effective ──────────────────────
async function scenarioDuplicateProtection() {
    console.log('▶ Duplicate-published confirmation still guards the Publish button');
    const page = bootPage({ storage: { 'nero.shopDesigner.lastDesignId': '1' } });
    await settle();
    if (page.pendingList(1)) {
        page.pendingList(1).resolve({ success: true, publications: [
            publicationRow(45, 1, CHANNEL_A, 555001),
        ] });
    }
    await settle();
    assert(page.publishButton().disabled === false, 'the design with a published row is loaded');
    setChannel(page, CHANNEL_A);

    // Declining the duplicate confirmation must send nothing.
    page.setConfirm(false);
    const confirmsBefore = page.confirms.length;
    page.publishButton().click();
    assert(page.confirms.length === confirmsBefore + 1 &&
        page.confirms[page.confirms.length - 1].indexOf('already has a PUBLISHED message in this exact channel') !== -1,
        'publishing again into the exact already-published channel asks first',
        JSON.stringify(page.confirms));
    assert(page.publishPosts.length === 0,
        'declining the duplicate confirmation sends no publish request');

    // Accepting it proceeds with the exact snowflake as a string.
    page.setConfirm(true);
    page.publishButton().click();
    assert(page.publishPosts.length === 1,
        'accepting the duplicate confirmation publishes deliberately');
    const post = page.publishPosts[0];
    assert(post.body.design_id === 1 && post.body.channel_id === CHANNEL_A &&
        typeof post.body.channel_id === 'string',
        'the publish request carries the design id and the exact channel snowflake',
        JSON.stringify(post.body));
    // The successful publish re-reads the list (on the response microtask);
    // answer it so Publish re-opens.
    await settle();
    const refresh = page.pendingList(1);
    if (refresh) {
        refresh.resolve({ success: true, publications: [
            publicationRow(45, 1, CHANNEL_A, 555001),
            publicationRow(46, 1, CHANNEL_A, 900001),
        ] });
    }
    await settle();
    assert(page.publishButton().disabled === false,
        'Publish is restored after the confirmed publish and list refresh');

    page.destroy();
}

// ── 8: the existing 20-choice Select Menu design stays intact + publishable
async function scenarioTwentyChoiceDesignPublishable() {
    console.log('▶ Existing 20-choice Select Menu design: intact, loaded, publishable');
    const page = bootPage({ storage: { 'nero.shopDesigner.lastDesignId': '1' } });
    await settle();
    if (page.pendingList(1)) page.pendingList(1).resolve({ success: true, publications: [] });
    await settle();

    // Reopen the saved design exactly as the admin would.
    page.root.querySelector('#sd-design-load').dispatch('click');
    await settle();

    assert(DESIGNER.entryIds(page.root).length === 20,
        'the reopened design still has all 20 Select Menu choices',
        String(DESIGNER.entryIds(page.root).length));
    assert(DESIGNER.menuList(page.root).length === 1 &&
        DESIGNER.menuCount(page.root, 0) === 20,
        'the twenty choices still live in ONE Select Menu',
        DESIGNER.menuList(page.root).length + '/' + DESIGNER.menuCount(page.root, 0));
    assert(page.root.querySelector('#sd-action-kind').value === 'select_menu' &&
        page.root.querySelector('#sd-action-source').value === 'options',
        'the Select Menu configuration reloads unchanged');
    assert(page.root.querySelector('#sd-dirty').hidden === true,
        'reopening the saved design establishes a clean baseline');

    // The publication list for the reopened design is loaded…
    assert(page.publishButton().disabled === false &&
        page.checklist().indexOf(LOADED_TEXT) !== -1,
        'the reopened design’s publication list is loaded, not waiting',
        page.checklist());

    // …so a valid channel makes it publishable end to end (faked transport).
    setChannel(page, CHANNEL_B);
    const confirmsBefore = page.confirms.length;
    page.publishButton().click();
    assert(page.publishPosts.length === 1 &&
        page.publishPosts[0].body.design_id === 1 &&
        page.publishPosts[0].body.channel_id === CHANNEL_B,
        'the 20-choice design publishes through the existing route',
        JSON.stringify(page.publishPosts.map(entry => entry.body)));
    assert(page.confirms.length === confirmsBefore,
        'a first publish into a fresh channel needs no duplicate confirmation');
    await settle();
    const refresh = page.pendingList(1);
    if (refresh) refresh.resolve({ success: true, publications: [] });
    await settle();
    assert(page.publishButton().disabled === false,
        'Publish is available again after the publish refresh');

    page.destroy();
}

// ── 4 (repeat): a second reload must behave the same way ───────────────────
async function scenarioSecondReload() {
    console.log('▶ A second reload of the editor still opens the Publish gate');
    const page = bootPage({ storage: { 'nero.shopDesigner.lastDesignId': '1' } });
    await settle();
    const request = page.pendingList(1);
    assert(request !== null,
        'a fresh reload again requests the preselected design’s publication list');
    if (request) request.resolve({ success: true, publications: [] });
    await settle();
    assert(page.publishButton().disabled === false &&
        page.checklist().indexOf(LOADED_TEXT) !== -1,
        'reloading the editor never permanently disables publishing',
        page.checklist());
    page.destroy();
}

async function main() {
    await scenarioReloadPreselect();
    await scenarioFailureAndRetry();
    await scenarioPendingSwitchRace();
    await scenarioDuplicateProtection();
    await scenarioTwentyChoiceDesignPublishable();
    await scenarioSecondReload();
    assert(unhandledRejections === 0,
        'no promise rejection escaped the page', String(unhandledRejections));
    console.log('\n' + pass + '/' + (pass + fail) + ' checks passed.');
    if (fail) process.exitCode = 1;
}
main().catch(error => { console.error(error); process.exitCode = 1; });
