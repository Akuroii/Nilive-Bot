'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.join(__dirname, '..');

function readFile(rel) {
    return fs.readFileSync(path.join(ROOT, rel), 'utf8');
}

function extractInlineScripts(html) {
    const scripts = [];
    const re = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi;
    let m;
    while ((m = re.exec(html)) !== null) {
        let code = m[1];
        code = code.replace(/\{\{[\s\S]*?\}\}/g, 'null');
        code = code.replace(/\{%[\s\S]*?%\}/g, '');
        scripts.push(code);
    }
    return scripts;
}

function testEmbedComposerFixes() {
    const sandbox = { console, window: null };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(readFile('dashboard/static/js/embed-composer.js'), sandbox, { filename: 'embed-composer.js' });
    const EC = sandbox.EmbedComposer;

    // 1. componentRowsHtml closes custom emoji <img> tag properly
    const html = EC.componentRowsHtml([
        [{ label: 'Fire', style: 1, emoji: '<:fire:123456789012345678>' }]
    ]);
    assert(html.includes('alt=":fire:"></span></button>'), 'emojiDisplay must close <img ...> tag');

    // 2. exportDiscordJson formats custom/animated emojis as Discord objects & caps at 5 Action Rows
    const exported = EC.exportDiscordJson(
        { content: '', embeds: [] },
        [{ label: 'B1', role_id: '101', color: 'blurple', emoji: '<a:spin:123456789012345679>' }],
        [
            { placeholder: 'S1', options: [{ label: 'O1', role_id: '201', emoji: '<:star:123456789012345680>' }] },
            { placeholder: 'S2', options: [{ label: 'O2', role_id: '202', emoji: '🔥' }] },
            { placeholder: 'S3', options: [{ label: 'O3', role_id: '203' }] },
            { placeholder: 'S4', options: [{ label: 'O4', role_id: '204' }] },
            { placeholder: 'S5 (overflow)', options: [{ label: 'O5', role_id: '205' }] },
        ],
        { exclusive: 0, max_roles: 0, require_confirmation: false }
    );
    assert.strictEqual(exported.flags, undefined, 'Must not set IS_COMPONENTS_V2 flags');
    assert.strictEqual(exported.components.length, 5, 'exportDiscordJson must cap at 5 Action Rows');
    assert.deepStrictEqual(JSON.parse(JSON.stringify(exported.components[0].components[0].emoji)), {
        id: '123456789012345679',
        name: 'spin',
        animated: true,
    });
    assert.deepStrictEqual(JSON.parse(JSON.stringify(exported.components[1].components[0].options[0].emoji)), {
        id: '123456789012345680',
        name: 'star',
        animated: false,
    });
    assert.deepStrictEqual(JSON.parse(JSON.stringify(exported.components[2].components[0].options[0].emoji)), {
        name: '🔥',
    });

    // 3. parseMessageJson warns when imported rows exceed 5 Action Rows
    const overJson = JSON.stringify({
        buttons: [{ label: 'B1', role_id: '101' }],
        select_menus: [1, 2, 3, 4, 5].map(i => ({
            placeholder: `S${i}`,
            options: [{ label: `O${i}`, role_id: String(200 + i) }],
        })),
    });
    const parsed = EC.parseMessageJson(overJson);
    assert(parsed.valid, 'parseMessageJson still returns state so user can trim rows');
    assert(parsed.warnings.some(w => w.code === 'ACTION_ROWS_EXCEEDED'), 'Must warn on >5 Action Rows');
    console.log('  PASS embed-composer.js emoji/row-cap/warning fixes');
}

async function testEmbedBuilderStudioSendSaveLoad() {
    const html = readFile('dashboard/templates/manage/embedbuilder.html');
    const script = extractInlineScripts(html)[0];
    assert(script, 'embedbuilder.html inline script must exist');

    const elements = new Map();
    const toasts = [];
    const fetchCalls = [];
    let savedTemplateDoc = null;

    function getEl(id) {
        if (!elements.has(id)) {
            const listeners = {};
            elements.set(id, {
                id,
                value: '',
                checked: false,
                innerHTML: '',
                textContent: '',
                style: {},
                dataset: {},
                classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
                addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
                click() { (listeners.click || []).forEach(fn => fn({ preventDefault() {}, target: this })); },
                querySelectorAll() { return []; },
                querySelector() { return null; },
                focus() {},
                scrollIntoView() {},
            });
        }
        return elements.get(id);
    }

    function FormDataStub() {
        this._fields = {};
        this.append = (k, v) => { this._fields[k] = v; };
    }

    const sandbox = {
        console,
        AbortController,
        FormData: FormDataStub,
        __CSRF_TOKEN__: 'csrf-studio-test',
        addEventListener: () => {},
        removeEventListener: () => {},
        setTimeout: () => 1,
        clearTimeout: () => {},
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        showToast: (msg, kind) => { toasts.push({ msg, kind }); },
        showConfirm: (_msg, onYes) => { onYes(); },
        setLoading: () => {},
        $: (sel) => ({
            val() {
                const id = String(sel).replace(/^#/, '');
                return getEl(id).value;
            },
        }),
        fetch: async (url, opts) => {
            fetchCalls.push({ url, opts });
            if (url === '/api/guild/roles') {
                return {
                    ok: true,
                    json: async () => ({
                        results: [
                            { id: '9001', text: 'Red', name: 'Red', assignable: true },
                            { id: '9002', text: 'Blue', name: 'Blue', assignable: true },
                        ],
                    }),
                };
            }
            if (url === '/api/embedbuilder/send') {
                return { ok: true, json: async () => ({ success: true, message_id: '8888888' }) };
            }
            if (url === '/api/embedbuilder/template/save') {
                savedTemplateDoc = JSON.parse(opts.body);
                return { ok: true, json: async () => ({ success: true }) };
            }
            if (url === '/api/embedbuilder/template/select_only_tpl') {
                return { ok: true, json: async () => ({ success: true, template: savedTemplateDoc }) };
            }
            return { ok: true, json: async () => ({ results: [], emojis: [], templates: [] }) };
        },
        EmbedComposer: null,
        document: {
            body: { addEventListener: () => {} },
            createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, appendChild() {}, setAttribute() {}, addEventListener() {} }),
            getElementById: getEl,
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener: () => {},
        },
        window: null,
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(readFile('dashboard/static/js/embed-composer.js'), sandbox, { filename: 'embed-composer.js' });
    vm.runInContext(script, sandbox, { filename: 'embedbuilder.inline.js' });
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));

    getEl('eb-send-channel').value = '555001';

    // 1. Empty select menu (0 options) must be blocked by preflight
    getEl('eb-json-input').value = JSON.stringify({
        content: '',
        embeds: [],
        buttons: [],
        select_menus: [{ placeholder: 'Empty menu', options: [] }],
    });
    getEl('eb-json-apply-btn').click();
    fetchCalls.length = 0;
    getEl('eb-send-btn').click();
    await new Promise(r => setImmediate(r));
    assert.strictEqual(fetchCalls.length, 0, 'Empty select menu must be blocked before fetch');
    assert(toasts.some(t => /at least 1 option/i.test(t.msg)), 'Should toast empty-option error');

    // 2. Unconfigured option (missing role_id) must be blocked by preflight
    getEl('eb-json-input').value = JSON.stringify({
        content: '',
        embeds: [],
        buttons: [],
        select_menus: [{ placeholder: 'Bad opt', options: [{ label: 'NoRole', role_id: '' }] }],
    });
    getEl('eb-json-apply-btn').click();
    toasts.length = 0;
    fetchCalls.length = 0;
    getEl('eb-send-btn').click();
    await new Promise(r => setImmediate(r));
    assert.strictEqual(fetchCalls.length, 0, 'Option without role_id must be blocked before fetch');
    assert(toasts.some(t => /assigned a target role/i.test(t.msg)));

    // 3. >5 Action Rows (1 button + 5 select menus = 6 rows) must be blocked by preflight
    getEl('eb-json-input').value = JSON.stringify({
        buttons: [{ label: 'B1', role_id: '9001', color: 'blurple' }],
        select_menus: [1, 2, 3, 4, 5].map(i => ({
            placeholder: `Menu ${i}`,
            options: [{ label: `Opt ${i}`, role_id: '9001' }],
        })),
    });
    getEl('eb-json-apply-btn').click();
    toasts.length = 0;
    fetchCalls.length = 0;
    getEl('eb-send-btn').click();
    await new Promise(r => setImmediate(r));
    assert.strictEqual(fetchCalls.length, 0, '>5 Action Rows must be blocked before fetch');
    assert(toasts.some(t => /5 Action Row/i.test(t.msg)));

    // 4. Select-menu-only message passes preflight and sends select_menus + panel_config
    getEl('eb-json-input').value = JSON.stringify({
        content: '',
        embeds: [],
        buttons: [],
        select_menus: [{
            placeholder: 'Pick a color',
            options: [
                { label: 'Red', role_id: '9001', description: 'Warm', emoji: '🔴', booster_only: true },
                { label: 'Blue', role_id: '9002', description: 'Cool', emoji: '🔵' },
            ],
        }],
        panel_config: { exclusive: 1, max_roles: 0, require_confirmation: true },
    });
    getEl('eb-json-apply-btn').click();

    // Check rendered select list DOM includes move buttons and <strong> label
    const renderedSelHtml = getEl('eb-selects-list').innerHTML;
    assert(renderedSelHtml.includes('data-action="move-opt-up"'), 'Must render move-opt-up button');
    assert(renderedSelHtml.includes('data-action="move-opt-down"'), 'Must render move-opt-down button');
    assert(renderedSelHtml.includes('<strong class="eb-select-opt-label">'), 'Must render <strong> option label');
    assert(renderedSelHtml.includes('eb-opt-booster-0'), 'Must render booster checkbox for select option');
    assert(getEl('eb-preview').innerHTML.includes('eb-comp-select'), 'Preview must render select menu');

    fetchCalls.length = 0;
    getEl('eb-send-btn').click();
    await new Promise(r => setImmediate(r));
    const sendCall = fetchCalls.find(c => c.url === '/api/embedbuilder/send');
    assert(sendCall, 'Select-menu-only send must invoke /api/embedbuilder/send');
    const sentPayload = JSON.parse(sendCall.opts.body._fields.payload_json);
    assert.strictEqual(sentPayload.flags, undefined, 'Must not include IS_COMPONENTS_V2 flags');
    assert.strictEqual(sentPayload.select_menus.length, 1);
    assert.strictEqual(sentPayload.select_menus[0].options[0].role_id, '9001');
    assert.strictEqual(sentPayload.panel_config.exclusive, 1);
    assert.strictEqual(sentPayload.panel_config.require_confirmation, true);

    // 5. Save Template includes select_menus + panel_config + X-CSRF-Token, and Load restores them
    getEl('eb-template-name').value = 'select_only_tpl';
    fetchCalls.length = 0;
    getEl('eb-save-template-btn').click();
    await new Promise(r => setImmediate(r));
    const saveCall = fetchCalls.find(c => c.url === '/api/embedbuilder/template/save');
    assert(saveCall, 'Must POST /api/embedbuilder/template/save');
    assert.strictEqual(saveCall.opts.headers['X-CSRF-Token'], 'csrf-studio-test');
    assert.strictEqual(savedTemplateDoc.select_menus.length, 1);
    assert.strictEqual(savedTemplateDoc.panel_config.exclusive, 1);

    // Reset state via blank JSON then load template back
    getEl('eb-json-input').value = JSON.stringify({ content: '', embeds: [], buttons: [], select_menus: [] });
    getEl('eb-json-apply-btn').click();
    assert.strictEqual(getEl('eb-selects-list').innerHTML.includes('eb-select-card'), false);

    getEl('eb-template-select').value = 'select_only_tpl';
    getEl('eb-load-template-btn').click();
    await new Promise(r => setImmediate(r));
    assert(getEl('eb-selects-list').innerHTML.includes('Pick a color') || getEl('eb-selects-list').innerHTML.includes('Red'),
        'Loading template must restore selectMenus into UI');
    assert.strictEqual(getEl('eb-panel-exclusive').value, '1');
    assert.strictEqual(getEl('eb-panel-confirm').checked, true);

    console.log('  PASS embedbuilder.html studio select-only send/preflight/save/load');
}

(async () => {
    testEmbedComposerFixes();
    await testEmbedBuilderStudioSendSaveLoad();
    console.log('ALL STUDIO SELECT FLOW JS CHECKS PASSED.');
})().catch(err => {
    console.error(err);
    process.exit(1);
});
