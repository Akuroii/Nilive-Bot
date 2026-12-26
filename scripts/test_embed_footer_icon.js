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

// H. A footer icon without footer text is refused, and never corrupted
check('H. icon-only footer is reported and survives re-import uncorrupted', () => {
    const e = EC.blankEmbed();
    e.footerIcon = 'https://example.com/i.png';
    assert.ok(/text is required/i.test(EC.footerError(e)));
    e.footer = '   ';
    assert.ok(/text is required/i.test(EC.footerError(e)));
    e.footer = '';
    const back = EC.embedFromApi(EC.cleanEmbedForPayload(e));
    assert.strictEqual(back.footer, '');
    assert.strictEqual(back.footerIcon, 'https://example.com/i.png');
    assert.deepEqual(EC.cleanEmbedForPayload(back).footer, { icon_url: 'https://example.com/i.png' });
});

// I. URL validation
check('I. malformed or unsupported footer icon URLs are refused', () => {
    const e = EC.blankEmbed();
    e.footer = 'text';
    for (const bad of ['not a url', 'ftp://x/a.png', 'https://', 'javascript:alert(1)', 'attachment://']) {
        e.footerIcon = bad;
        assert.ok(EC.footerError(e), 'must reject ' + bad);
    }
    for (const good of ['', '  ', 'http://x.test/a.png', ' https://x.test/a.png ', 'attachment://a.png']) {
        e.footerIcon = good;
        assert.strictEqual(EC.footerError(e), null, 'must accept ' + JSON.stringify(good));
    }
    e.footerIcon = ' https://x.test/a.png ';
    assert.strictEqual(EC.cleanEmbedForPayload(e).footer.icon_url, 'https://x.test/a.png');
});

// J. Errors name the embed; preview and JSON import agree
check('J. per-embed message, preview and JSON import flag bad footers', () => {
    const bad = EC.blankEmbed();
    bad.footerIcon = 'https://example.com/i.png';
    assert.ok(/^Embed 2: /.test(EC.footerErrorForEmbeds([EC.blankEmbed(), bad])));
    const box = sandbox.document.getElementById('ebPreview');
    EC.renderPreview(box, { embeds: [bad] });
    assert.ok(!box.innerHTML.includes('<img class="eb-pe-footer-icon"'));
    assert.ok(box.innerHTML.includes('Footer text is required'));
    const parsed = EC.parseMessageJson(JSON.stringify({ embeds: [{ footer: { icon_url: 'https://x/i.png' } }] }));
    assert.ok(parsed.warnings.some(w => w.code === 'FOOTER_ICON_INVALID'));
});

console.log(`\n${passed}/${passed} executable Footer Icon URL checks passed.`);
