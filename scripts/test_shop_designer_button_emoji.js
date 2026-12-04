#!/usr/bin/env node
'use strict';
// End-to-end Shop Designer Button label coverage: plain Unicode, static and
// animated custom tokens, emoji-only labels, invalid tokens, preview rendering,
// and saved-draft round trips. API calls are mocked; nothing is published.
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

const rootDir = path.join(__dirname, '..');
const js = (...parts) => path.join(rootDir, 'dashboard', 'static', 'js', ...parts);
const PRODUCTS = Array.from({ length: 4 }, (_, index) => ({
    id: 7101 + index,
    name: 'Emoji Product ' + (index + 1),
    type: 'custom',
    price: 100 + index,
    price_diamonds: null,
    enabled: 1,
    current_stock: null,
    max_stock: null,
    prestige_tier: null,
    featured: 0,
    category_id: null,
    option_of_id: null,
}));
const PRESTIGE_VI = '<:PRESTIGEVI:1575899124119773355>';
const LABELS = [
    'Buy <:coin:123456789012345678>',
    '<a:loading:123456789012345679>',
    '🛍️ Purchase',
    '<:broken:not-a-snowflake>',
];

async function main() {
    const dom = createDom();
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

    const template = parseTemplate(fs.readFileSync(path.join(rootDir, 'dashboard/templates/manage/shopdesigner.html'), 'utf8'));
    const root = materialize(findById(template, 'sd-root'), dom.document);
    dom.attach(root);
    const calls = [];
    let savedRecord = null;

    function previewFor(body) {
        const warnings = [];
        const entries = body.action.entries.map((entry, index) => {
            const product = PRODUCTS.find(row => row.id === entry.product_id);
            const rawLabel = String(entry.label || '');
            const candidates = rawLabel.match(/<a?:[^<>]*(?:>|$)/g) || [];
            const valid = rawLabel.match(/<a?:[A-Za-z0-9_]{2,32}:[0-9]+>/g) || [];
            let label = rawLabel;
            let emoji = String(entry.emoji || '');
            if (candidates.length === 1 && valid.length === 1 && candidates[0] === valid[0]) {
                emoji = valid[0];
                label = rawLabel.replace(valid[0], '').replace(/\s{2,}/g, ' ').trim();
            } else if (candidates.length) {
                label = rawLabel.replace(/<a?:[^<>]*(?:>|$)/g, '').replace(/\s{2,}/g, ' ').trim();
                warnings.push({
                    code: 'invalid_button_emoji',
                    path: 'action.entries.' + index + '.label',
                    message: 'Invalid custom emoji token was removed from the label.',
                });
            }
            if (!rawLabel && !emoji) label = 'Buy ' + product.name;
            if (rawLabel && candidates.length && !valid.length && !label && !emoji) label = 'Buy ' + product.name;
            return {
                product_id: product.id,
                custom_id: 'shop_buy_' + product.id,
                label,
                description: '',
                emoji,
                style: 'green',
                free: false,
            };
        });
        return {
            success: true,
            preview: {
                mode: 'per_product', content: '', embeds: [], warnings,
                tokens: { values: {}, used: [] },
                action: { kind: 'buttons', style: 'green', entries },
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
                    id: 77,
                    name: body.name,
                    source_template_name: body.source_template_name || null,
                    design: JSON.parse(JSON.stringify(body.design)),
                };
                return Promise.resolve({ success: true, design: JSON.parse(JSON.stringify(savedRecord)) });
            }
            if (url === '/api/shop-publisher/catalog') return Promise.resolve({ products: PRODUCTS, templates: [] });
            if (url === '/api/shop-publisher/categories') return Promise.resolve({ categories: [] });
            if (url === '/api/shop-publisher/preview' && method === 'POST') return Promise.resolve(previewFor(body));
            return Promise.reject(Error('unexpected request ' + method + ' ' + url));
        },
        isDestroyed() { return false; },
    };

    function setButtonLabel(productId, value) {
        const row = root.querySelector('#sd-action-entries').children.find(entry =>
            entry.getAttribute('data-action-product-id') === String(productId));
        const label = row.querySelectorAll('input').find(input =>
            input.getAttribute('data-action-field') === 'label');
        label.value = value;
        root.querySelector('#sd-action-entries').dispatch('input', { target: label });
    }

    pages['shop-designer'].init(root, ctx);
    await settle();
    const available = root.querySelector('#sd-available');
    for (const product of PRODUCTS) {
        const button = available.querySelectorAll('button').find(node =>
            node.getAttribute('data-add-product') === String(product.id));
        if (button) available.dispatch('click', { target: button });
    }
    for (const product of PRODUCTS) {
        const select = root.querySelector('#sd-action-product');
        select.value = String(product.id);
        root.querySelector('#sd-action-add').dispatch('click');
    }
    for (let index = 0; index < LABELS.length; index += 1) {
        setButtonLabel(PRODUCTS[index].id, LABELS[index]);
    }

    root.querySelector('#sd-action-validate').dispatch('click');
    await settle();
    const previewCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
    assert(previewCall && previewCall.body.action.kind === 'buttons' &&
        previewCall.body.action.entries.map(entry => entry.label).join('|') === LABELS.join('|'),
        'the Designer sends static, animated, Unicode, and invalid label text to the existing preview route unchanged');

    const purchase = root.querySelector('#sd-preview-purchase');
    const buttons = purchase.querySelectorAll('.sp-buy-button');
    assert(buttons.length === 4, 'complete preview renders the four resolved purchase buttons');
    const firstImage = buttons[0].querySelectorAll('img')[0];
    assert(firstImage && firstImage.getAttribute('src') ===
        'https://cdn.discordapp.com/emojis/123456789012345678.png?size=32&quality=lossless' &&
        firstImage.getAttribute('alt') === ':coin:',
        'static token embedded in a text label renders as the corresponding custom emoji image');
    const animatedImage = buttons[1].querySelectorAll('img')[0];
    assert(animatedImage && animatedImage.getAttribute('src') ===
        'https://cdn.discordapp.com/emojis/123456789012345679.gif?size=32&quality=lossless' &&
        !buttons[1].querySelectorAll('.sp-buy-text').length,
        'animated emoji-only label renders as a GIF with no synthesized text');
    assert(deepText(buttons[2]).includes('🛍️ Purchase') && !buttons[2].querySelectorAll('img').length,
        'Unicode emoji in normal label text remains visible text, not parsed as a custom token');
    assert(deepText(buttons[3]).includes('Buy Emoji Product 4') &&
        !deepText(buttons[3]).includes('<:broken:not-a-snowflake>') &&
        root.querySelector('#sd-preview-warnings').querySelectorAll('[data-code="invalid_button_emoji"]').length === 1,
        'invalid token is warned about and never shown literally in preview');

    root.querySelector('#sd-design-name').value = 'Button emojis';
    root.querySelector('#sd-design-name').dispatch('input');
    root.querySelector('#sd-design-save').dispatch('click');
    await settle();
    const saveCall = calls.filter(call => call.url === '/api/shop-publisher/designs' && call.method === 'POST').slice(-1)[0];
    assert(saveCall && saveCall.body.design.action.entries.map(entry => entry.label).join('|') === LABELS.join('|'),
        'Save persists the original editable label strings without overwriting them with resolved output');

    pages['shop-designer'].destroy();
    const nextDom = createDom();
    const nextRoot = materialize(findById(parseTemplate(fs.readFileSync(
        path.join(rootDir, 'dashboard/templates/manage/shopdesigner.html'), 'utf8')),
        'sd-root'), nextDom.document);
    nextDom.attach(nextRoot);
    pages['shop-designer'].init(nextRoot, ctx);
    await settle();
    const designSelect = nextRoot.querySelector('#sd-design-select');
    designSelect.value = '77';
    designSelect.dispatch('change');
    nextRoot.querySelector('#sd-design-load').dispatch('click');
    await settle();
    const restored = nextRoot.querySelector('#sd-action-entries').children.map(entry => {
        const label = entry.querySelectorAll('input').find(input =>
            input.getAttribute('data-action-field') === 'label');
        return label && label.value;
    });
    assert(restored.join('|') === LABELS.join('|'),
        'a fresh Designer load restores the exact original custom-emoji label syntax');
    nextRoot.querySelector('#sd-action-validate').dispatch('click');
    await settle();
    const restoredPreview = nextRoot.querySelector('#sd-preview-purchase');
    assert(restoredPreview.querySelectorAll('.sp-buy-button')[0].querySelectorAll('img').length === 1 &&
        restoredPreview.querySelectorAll('.sp-buy-button')[1].querySelectorAll('img').length === 1,
        'reloaded custom static and animated labels render the same emoji images in preview');

    const prestigeRow = nextRoot.querySelector('#sd-action-entries').children.find(entry =>
        entry.getAttribute('data-action-product-id') === String(PRODUCTS[0].id));
    const prestigeLabel = prestigeRow.querySelectorAll('input').find(input =>
        input.getAttribute('data-action-field') === 'label');
    prestigeLabel.value = 'Prestige ' + PRESTIGE_VI;
    nextRoot.querySelector('#sd-action-entries').dispatch('input', { target: prestigeLabel });
    nextRoot.querySelector('#sd-action-validate').dispatch('click');
    await settle();
    const prestigePreviewButton = nextRoot.querySelector('#sd-preview-purchase')
        .querySelectorAll('.sp-buy-button')[0];
    const prestigePreviewEmoji = prestigePreviewButton.querySelectorAll('img')[0];
    assert(prestigePreviewEmoji && prestigePreviewEmoji.getAttribute('src') ===
        'https://cdn.discordapp.com/emojis/1575899124119773355.png?size=32&quality=lossless' &&
        prestigePreviewEmoji.getAttribute('alt') === ':PRESTIGEVI:' &&
        deepText(prestigePreviewButton).includes('Prestige'),
        'PRESTIGEVI renders beside the unchanged Prestige label in the Designer preview');

    pages['shop-designer'].destroy();
    console.log('\n' + pass + '/' + (pass + fail) + ' checks passed.');
    if (fail) process.exitCode = 1;
}
main().catch(error => { console.error(error); process.exitCode = 1; });
