#!/usr/bin/env node
/**
 * Executable runtime regression tests for Footer Icon URL in
 * dashboard/static/js/embed-composer.js (via window.EmbedComposer).
 */
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const composerPath = path.join(__dirname, '..', 'dashboard', 'static', 'js', 'embed-composer.js');
const code = fs.readFileSync(composerPath, 'utf8');

// Minimal DOM + window sandbox to execute embed-composer.js
const elements = {};
function makeEl(id) {
    return {
        id,
        innerHTML: '',
        value: '',
        style: {},
        classList: { add() {}, remove() {}, toggle() {} },
        addEventListener() {},
        querySelector() { return null; },
        querySelectorAll() { return []; },
    };
}
const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    URL,
    document: {
        getElementById(id) {
            if (!elements[id]) elements[id] = makeEl(id);
            return elements[id];
        },
        querySelector() { return null; },
        querySelectorAll() { return []; },
        addEventListener() {},
    },
    window: {},
    fetch: async () => ({ ok: true, json: async () => ({}) }),
};
sandbox.window = sandbox;
vm.runInNewContext(code, sandbox, { filename: 'embed-composer.js' });

const EC = sandbox.window.EmbedComposer;
assert.ok(EC && typeof EC.cleanEmbedForPayload === 'function', 'EmbedComposer must be exposed on window');

let passed = 0;
function check(name, fn) {
    fn();
    passed++;
    console.log(`  OK  ${name}`);
}

// A. Footer text without icon
check('A. Footer text without icon produces valid payload with no icon_url', () => {
    const e = EC.blankEmbed();
    e.footer = 'Hello footer';
    assert.strictEqual(EC.embedHasContent(e), true);
    const out = EC.cleanEmbedForPayload(e);
    assert.deepEqual(out.footer, { text: 'Hello footer' });
    assert.strictEqual('icon_url' in out.footer, false);
});

// B. Footer text with valid icon URL + API round-trip
check('B. Footer text with valid icon URL serializes and round-trips via embedFromApi', () => {
    const e = EC.blankEmbed();
    e.footer = 'Footer Text';
    e.footerIcon = 'https://example.com/icon.png';
    const out = EC.cleanEmbedForPayload(e);
    assert.deepEqual(out.footer, {
        text: 'Footer Text',
        icon_url: 'https://example.com/icon.png',
    });
    const back = EC.embedFromApi(out);
    assert.strictEqual(back.footer, 'Footer Text');
    assert.strictEqual(back.footerIcon, 'https://example.com/icon.png');
});

// C. Empty icon URL
check('C. Empty icon URL preserves footer text and omits icon_url', () => {
    const e = EC.blankEmbed();
    e.footer = 'Only text';
    e.footerIcon = '';
    const out = EC.cleanEmbedForPayload(e);
    assert.deepEqual(out.footer, { text: 'Only text' });
    assert.strictEqual('icon_url' in out.footer, false);
});

// F. Preview rendering
check('F. renderPreview renders both footer icon and footer text', () => {
    const previewBox = sandbox.document.getElementById('ebPreview');
    const e = EC.blankEmbed();
    e.footer = 'Preview Footer';
    e.footerIcon = 'https://example.com/f.png';
    EC.renderPreview(previewBox, { embeds: [e] });
    assert.ok(previewBox.innerHTML.includes('eb-pe-footer-icon'), 'preview must include footer icon img');
    assert.ok(previewBox.innerHTML.includes('https://example.com/f.png'), 'preview must include icon URL');
    assert.ok(previewBox.innerHTML.includes('Preview Footer'), 'preview must include footer text');
});

// G. Import/export Discord-shaped JSON round-trip
check('G. embedsFromApi + cleanEmbedsForPayload preserves footer text and icon_url', () => {
    const discordPayload = [{
        title: 'T',
        footer: { text: 'Imported', icon_url: 'https://cdn.example.com/a.png' },
    }];
    const editorEmbeds = EC.embedsFromApi(discordPayload);
    assert.strictEqual(editorEmbeds[0].footer, 'Imported');
    assert.strictEqual(editorEmbeds[0].footerIcon, 'https://cdn.example.com/a.png');
    const reExported = EC.cleanEmbedsForPayload(editorEmbeds);
    assert.deepEqual(reExported[0].footer, {
        text: 'Imported',
        icon_url: 'https://cdn.example.com/a.png',
    });
});

console.log(`\n${passed}/${passed} executable Footer Icon URL checks passed.`);
