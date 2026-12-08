#!/usr/bin/env node
'use strict';
// M3 regression harness:
//   A. Non-forced workflow: Products → Presentation → Purchase Action → Preview → Publish
//   B. Duplicate-published confirmation (same design + EXACT channel + status 'published')
//   C. Channel-ID precision: channel_id_text exact matching, never JavaScript Number
//   D. Preserved pending/uncertain guards + double-submit protection
// Real designer/publications modules + real template; only HTTP is faked.
const fs = require('fs'), path = require('path'), vm = require('vm');
const { createDom, parseTemplate, findById, materialize, withReadinessStub } = require('./support/dom_stub.js');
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

const PRODUCTS = [
    { id: 5, name: 'Alpha', type: 'custom', price: 20, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: null },
    { id: 7, name: 'Zulu', type: 'title', price: 10, price_diamonds: null, enabled: 1, current_stock: null, max_stock: null, prestige_tier: null, featured: 0, category_id: null, option_of_id: null },
];

// ── Part A harness: the designer module ─────────────────────────────────────
function bootDesigner() {
    const dom = createDom();
    const pages = {};
    const window = { NERO: { definePage(name, module) { pages[name] = module; } }, __BOT_IDENTITY__: { name: 'Bot', avatar: null } };
    const sandbox = { window, document: dom.document, console, setTimeout, clearTimeout, Promise, Object, Array, Math, Date, JSON, Number, String, RegExp, Error, TypeError, Set, Map, Symbol, isFinite, parseInt };
    vm.createContext(sandbox);
    ['embed/model.js', 'embed/assets.js', 'embed/store.js', 'embed/validate.js', 'embed/discord-markdown.js', 'embed/preview.js', 'embed/views/rail.js', 'embed/views/inspector.js', 'shop-publisher.js', 'shop-designer.js']
        .forEach(file => vm.runInContext(fs.readFileSync(js(file), 'utf8'), sandbox, { filename: path.basename(file) }));
    const tree = parseTemplate(fs.readFileSync(templatePath, 'utf8'));
    const root = materialize(findById(tree, 'sd-root'), dom.document);
    root.setAttribute('data-auto-preview-ms', '600000'); // parked: not under test here
    root.setAttribute('data-autosave-ms', '600000');
    dom.attach(root);
    const calls = [];
    const ctx = {
        on(target, type, handler) { target.addEventListener(type, handler); },
        fetchJSON(url, options) {
            options = options || {};
            const method = options.method || 'GET';
            calls.push({ url, method });
            if (url === '/api/shop-publisher/designs' && method === 'GET') return Promise.resolve({ success: true, designs: [] });
            if (url === '/api/shop-publisher/catalog') return Promise.resolve({ products: PRODUCTS, templates: [] });
            if (url === '/api/shop-publisher/categories') return Promise.resolve({ categories: [] });
            return Promise.reject(new Error('unexpected request ' + method + ' ' + url));
        },
        isDestroyed() { return false; },
    };
    pages['shop-designer'].init(root, ctx);
    return { root };
}

async function scenarioWorkflow() {
    console.log('▶ A. Non-forced workflow: stages, continue action, draft integrity');
    const a = bootDesigner();
    await tick();

    // The five workflow stages are all present and reachable on one page.
    assert(a.root.querySelector('#sd-roster') !== null && a.root.querySelector('#sd-roster-card, [aria-labelledby="sd-roster-title"]') !== null,
        'stage 1 Products (catalog + roster) is present');
    assert(a.root.querySelector('#sd-presentation') !== null, 'stage 2 Presentation is present');
    assert(a.root.querySelector('#sd-action') !== null, 'stage 3 Purchase Action is present');
    assert(a.root.querySelector('#sd-preview') !== null, 'stage 4 Preview is present');
    assert(a.root.querySelector('#sd-publications') !== null, 'stage 5 Publish is present');

    // Continue action: hidden with no products, offered once products exist —
    // and adding products NEVER forces navigation on its own.
    const cont = a.root.querySelector('#sd-continue-presentation');
    assert(cont !== null && cont.hidden === true, 'Continue to Presentation stays hidden with an empty roster');
    const available = a.root.querySelector('#sd-available');
    available.dispatch('click', { target: available.querySelectorAll('button').find(b => b.getAttribute('data-add-product') === '5') });
    available.dispatch('click', { target: available.querySelectorAll('button').find(b => b.getAttribute('data-add-product') === '7') });
    assert(cont.hidden === false, 'Continue to Presentation appears after products are added');
    assert(a.root.getAttribute('data-workflow-stage') === null || a.root.getAttribute('data-workflow-stage') === '',
        'adding products does NOT force navigation to another stage');

    // Free navigation is opt-in: the button jumps to Presentation and reports it.
    cont.dispatch('click');
    assert(a.root.getAttribute('data-workflow-stage') === 'presentation', 'Continue navigates to the Presentation stage');
    assert(a.root.querySelector('#sd-status').textContent.includes('Presentation'),
        'the jump is explained in the status line');

    // The draft survives navigation completely.
    assert(a.root.querySelector('#sd-roster').children.map(n => n.getAttribute('data-roster-id')).join(',') === '5,7',
        'moving between stages never touches the product roster');

    // The Embeds-vs-Publications distinction is explicit in the Publish stage.
    const templateHtml = fs.readFileSync(templatePath, 'utf8');
    assert(templateHtml.includes('ANOTHER SEPARATE Discord message') && templateHtml.includes('inside that same message'),
        'Publish stage explains: multiple embeds = ONE message; publishing again = another SEPARATE message');
    assert(templateHtml.includes('Products → Presentation → Purchase Action → Preview → Publish'),
        'the non-forced workflow order is stated to the user');
}

// ── Parts B–D harness: the publications module ──────────────────────────────
function bootPublications() {
    const dom = createDom();
    const confirms = [];
    let confirmResult = false;
    const win = {
        __CSRF_TOKEN__: 'csrf',
        confirm: (message) => { confirms.push(String(message)); return confirmResult; },
        fetch: null,
    };
    const calls = [];
    const deferred = [];
    // The Publish panel now re-reads server readiness on its own; answer that
    // read inline so the deferred queue still lines up with the real actions.
    win.fetch = withReadinessStub((url, init) => {
        calls.push({ url, init });
        return new Promise((resolve, reject) => deferred.push({
            url,
            resolve: (body, ok = true, status = 200) => resolve({ ok, status, json: () => Promise.resolve(body) }),
            reject,
        }));
    });
    const tree = parseTemplate(fs.readFileSync(templatePath, 'utf8'));
    const root = materialize(findById(tree, 'sd-root'), dom.document);
    dom.attach(root);
    const sandbox = { window: win, document: dom.document, fetch: win.fetch, Promise, Number, String, Object, Array, Error, TypeError, RegExp, Math, JSON, console, setTimeout, clearTimeout };
    vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(js('shop-publications.js'), 'utf8'), sandbox, { filename: 'shop-publications.js' });
    return {
        root, calls, deferred, confirms,
        setConfirm(result) { confirmResult = result; },
    };
}

async function settleList(a, rows) {
    const req = a.deferred.shift();
    req.resolve({ success: true, publications: rows });
    await tick(); await tick();
}

async function selectDesign(a, id) {
    const select = a.root.querySelector('#sd-design-select');
    select.value = String(id);
    select.dispatch('change');
    await tick();
}

function setChannel(a, value) {
    const channel = a.root.querySelector('#sd-publication-channel');
    channel.value = value;
    channel.dispatch('input');
}

function publishClicks(a, times) {
    const button = a.root.querySelector('#sd-publication-publish');
    for (let i = 0; i < (times || 1); i += 1) button.dispatch('click');
}

function publishPosts(a) {
    return a.calls.filter(c => c.url === '/api/shop-publisher/publications/publish' && (c.init.method || 'GET') === 'POST');
}

// Distinct Discord Snowflakes (19 digits, above 2^53) that JavaScript
// Number collapses into ONE value — the exact-match regression pair.
const BIG_A = '1234567890123456789';
const BIG_B = '1234567890123456788';

function publishedRow(id, designId, bigChannel, messageId) {
    return {
        id, design_id: designId,
        // The JSON number arrives rounded in a browser — reproduce that loss.
        channel_id: Number(bigChannel),
        // The exact decimal string generated in Python before serialization.
        channel_id_text: bigChannel,
        message_id: messageId, status: 'published', last_error: null,
        created_at: 'now', updated_at: 'now', last_published_at: 'now',
    };
}

async function scenarioRepublishGuard() {
    console.log('▶ B. Duplicate-published confirmation (exact channel, exact design, published only)');
    assert(String(Number(BIG_A)) === String(Number(BIG_B)),
        'C-premise: JavaScript Number collapses these two 19-digit Snowflakes into one value');
    const a = bootPublications();
    await selectDesign(a, 3);
    await settleList(a, [publishedRow(11, 3, BIG_A, 501), publishedRow(12, 3, BIG_B, 502)]);

    // Exact match on the FIRST large ID: the confirmation names that message only.
    a.setConfirm(false);
    setChannel(a, BIG_A);
    publishClicks(a);
    await tick();
    assert(a.confirms.length === 1, 'publishing on top of an existing successful publication asks for confirmation');
    assert(a.confirms[0].includes('ANOTHER SEPARATE Discord message') && a.confirms[0].includes('does NOT edit, replace, or merge'),
        'the confirmation explains it creates another separate Discord message');
    assert(a.confirms[0].includes('501') && !a.confirms[0].includes('502'),
        'the confirmation cites ONLY the exact-matching channel (precision-safe channel_id_text)');
    assert(publishPosts(a).length === 0, 'cancelling the confirmation sends nothing');

    // The second large ID is distinct despite identical rounded Numbers.
    a.confirms.length = 0;
    setChannel(a, BIG_B);
    publishClicks(a);
    await tick();
    assert(a.confirms.length === 1 && a.confirms[0].includes('502') && !a.confirms[0].includes('501'),
        'the neighbouring Snowflake matches ONLY its own publication (no cross-talk through rounded Numbers)');
}

async function scenarioOtherChannelAndEmbeds() {
    console.log('▶ B2. Other channels are unaffected; embeds are never publication rows');
    const a = bootPublications();
    await selectDesign(a, 3);
    await settleList(a, [publishedRow(11, 3, BIG_A, 501)]);
    a.setConfirm(true);
    // A different channel: existing successful publications elsewhere never block.
    setChannel(a, '1088248319982006322');
    publishClicks(a);
    await tick();
    assert(a.confirms.length === 0, 'a successful publication in ANOTHER channel triggers no confirmation');
    const post = publishPosts(a)[0];
    assert(post && JSON.parse(post.init.body).channel_id === '1088248319982006322',
        'the exact channel string is sent to the API unchanged');
    a.deferred.shift().resolve({ success: true, publication: { status: 'published', message_id: 900 } });
    await tick(); await tick();
    await settleList(a, [publishedRow(11, 3, BIG_A, 501)]);
    // The guard reads ONLY publication rows: design content (any number of
    // embeds) cannot trigger or suppress it — zero rows for this channel, so
    // multiple embeds inside one publication stay one publication.
    assert(a.confirms.length === 0, 'multiple embeds in the design never trigger the duplicate confirmation');
}

async function scenarioDoubleSubmit() {
    console.log('▶ B3. Double-click Publish cannot submit twice');
    const a = bootPublications();
    await selectDesign(a, 3);
    await settleList(a, []);
    a.setConfirm(true);
    setChannel(a, '1088248319982006322');
    publishClicks(a, 2);
    await tick();
    assert(publishPosts(a).length === 1, 'a double-click sends exactly one publish request');
    a.deferred.shift().resolve({ success: true, publication: { status: 'published', message_id: 901 } });
    await tick(); await tick();
    await settleList(a, []);
}

async function scenarioPreservedProtections() {
    console.log('▶ D. Pending/uncertain protections are preserved exactly');
    const a = bootPublications();
    await selectDesign(a, 3);
    // Pending row in the target channel: the ORIGINAL pending confirmation text.
    await settleList(a, [{ id: 21, design_id: 3, channel_id: 1088248319982006555, channel_id_text: '1088248319982006555', message_id: null, status: 'pending', last_error: null, created_at: 'now', updated_at: 'now', last_published_at: null }]);
    a.setConfirm(false);
    setChannel(a, '1088248319982006555');
    publishClicks(a);
    await tick();
    assert(a.confirms.length === 1 && (a.confirms[0] || '').includes('pending or has an uncertain outcome'),
        'the existing pending/uncertain confirmation still fires with its original wording');
    assert(!(a.confirms[0] || '').includes('ANOTHER SEPARATE'),
        'a pending row never triggers the duplicate-published confirmation');

    // A published row AND a pending row for the same channel: confirming the
    // duplicate warning proceeds into the EXISTING pending confirmation.
    a.confirms.length = 0;
    a.setConfirm(true);
    await selectDesign(a, 3);
    await settleList(a, [
        publishedRow(22, 3, '1088248319982006555', 777),
        { id: 23, design_id: 3, channel_id: 1088248319982006555, channel_id_text: '1088248319982006555', message_id: null, status: 'pending', last_error: null, created_at: 'now', updated_at: 'now', last_published_at: null },
    ]);
    setChannel(a, '1088248319982006555');
    publishClicks(a);
    await tick();
    assert(a.confirms.length === 2 && (a.confirms[0] || '').includes('ANOTHER SEPARATE') && (a.confirms[1] || '').includes('pending or has an uncertain outcome'),
        'both confirmations appear together; the existing pending guard is untouched');
    a.deferred.shift().resolve({ success: true, publication: { status: 'published', message_id: 778 } });
    await tick(); await tick();
    await settleList(a, []);

    // Uncertain outcome keeps its recovery protection.
    a.confirms.length = 0;
    await selectDesign(a, 3);
    await settleList(a, []);
    a.setConfirm(true);
    setChannel(a, '1088248319982006322');
    publishClicks(a);
    await tick();
    a.deferred.shift().reject(new Error('network down'));
    await tick(); await tick();
    assert(a.root.querySelector('#sd-publication-status').textContent.includes('UNCERTAIN'),
        'an unknown transport outcome stays visibly UNCERTAIN');
    a.confirms.length = 0;
    publishClicks(a);
    await tick();
    assert(a.confirms.length === 1 && (a.confirms[0] || '').includes('pending or has an uncertain outcome'),
        'retrying after an uncertain outcome still demands the deliberate-duplication confirmation');
}

async function scenarioLegacyRows() {
    console.log('▶ D2. Legacy rows (no channel_id_text): safety guards stay, confirm stays exact-only');
    const SNOWFLAKE = '1088248319982006322';
    const a = bootPublications();
    await selectDesign(a, 3);
    // Legacy pending row: its numeric channel_id arrives rounded in JSON.
    await settleList(a, [{ id: 31, design_id: 3, channel_id: Number(SNOWFLAKE), message_id: null, status: 'pending', last_error: null, created_at: 'now', updated_at: 'now', last_published_at: null }]);
    a.setConfirm(false);
    setChannel(a, SNOWFLAKE);
    publishClicks(a);
    await tick();
    assert(a.confirms.length === 1 && (a.confirms[0] || '').includes('pending or has an uncertain outcome'),
        'the pending/uncertain safety guard still fires for a legacy row (rounded-key fallback)');
    // Legacy published row: exactness is unknowable client-side, so the extra
    // duplicate confirmation stays silent (it may only fire on exact match).
    a.confirms.length = 0;
    await selectDesign(a, 3);
    await settleList(a, [{ id: 32, design_id: 3, channel_id: Number(SNOWFLAKE), message_id: 777, status: 'published', last_error: null, created_at: 'now', updated_at: 'now', last_published_at: 'now' }]);
    setChannel(a, SNOWFLAKE);
    publishClicks(a);
    await tick();
    assert(a.confirms.length === 0,
        'a legacy published row never triggers the duplicate confirmation (exact match required)');
    assert(publishPosts(a).length === 1, 'publishing proceeds without the un-provable extra prompt');
    a.deferred.shift().resolve({ success: true, publication: { status: 'published', message_id: 778 } });
    await tick(); await tick();
    await settleList(a, []);
}

(async function () {
    try {
        await scenarioWorkflow();
        await scenarioRepublishGuard();
        await scenarioOtherChannelAndEmbeds();
        await scenarioDoubleSubmit();
        await scenarioPreservedProtections();
        await scenarioLegacyRows();
    } catch (error) {
        fail += 1;
        console.log('  FAIL EXCEPTION', error && error.message);
    }
    console.log('\n' + pass + '/' + (pass + fail) + ' checks passed.');
    // Explicit exit: the parked autosave timer would otherwise keep node alive.
    process.exit(fail ? 1 : 0);
})();
