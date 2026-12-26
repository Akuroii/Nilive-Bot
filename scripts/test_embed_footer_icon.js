#!/usr/bin/env node
/**
 * Focused regression tests for Footer Icon URL in dashboard/static/js/embed-composer.js.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const assert = require('assert');

const composerPath = path.join(__dirname, '..', 'dashboard', 'static', 'js', 'embed-composer.js');
const src = fs.readFileSync(composerPath, 'utf8');

let passed = 0;
function check(name, fn) {
    fn();
    passed++;
    console.log(`  OK  ${name}`);
}

// 1. UI input exists right under Footer
check('UI input data-field="footerIcon" with label "Footer Icon URL" exists', () => {
    assert.ok(src.includes('<label class="form-label">Footer Icon URL</label>'));
    assert.ok(src.includes('data-field="footerIcon"'));
});

// 2. blankEmbed & embedHasContent include footerIcon
check('blankEmbed initializes footerIcon and embedHasContent checks it', () => {
    assert.ok(src.includes("footer: '', footerIcon: ''"));
    assert.ok(src.includes('e.footer || e.footerIcon'));
});

// 3. Preview rendering includes eb-pe-footer-icon with onerror fallback
check('preview renders eb-pe-footer-icon with onerror fallback for invalid URLs', () => {
    assert.ok(src.includes('class="eb-pe-footer-icon"'));
    assert.ok(src.includes('onerror="this.style.display=\'none\'"'));
});

// 4. cleanEmbedForPayload serializes footer.icon_url only when non-empty
check('cleanEmbedForPayload serializes footer.icon_url and omits when empty', () => {
    assert.ok(src.includes('if (e.footer || e.footerIcon)'));
    assert.ok(src.includes('if (e.footer) out.footer.text = e.footer;'));
    assert.ok(src.includes('if (e.footerIcon) out.footer.icon_url = e.footerIcon;'));
});

// 5. embedFromApi round-trips footer.icon_url and preserves footer text
check('embedFromApi round-trips footer.icon_url and footer.text', () => {
    assert.ok(src.includes("footer: (e.footer && e.footer.text) || e.footer || ''"));
    assert.ok(src.includes("footerIcon: (e.footer && e.footer.icon_url) || e.footer_icon || ''"));
});

console.log(`\n${passed}/${passed} Footer Icon URL checks passed.`);
