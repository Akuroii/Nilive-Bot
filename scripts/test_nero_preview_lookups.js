#!/usr/bin/env node
/* ═══════════════════════════════════════════════════════════════
   Nero message editor — preview names for <@&role> and <#channel>.

   The preview used to show the raw ids. The server's role and channel
   lists are already loaded for the pickers; the preview must use them,
   escape them (a role name is text someone else typed), fall back to the
   id for anything unlisted, and never let one render's names leak into
   the next.

   Run:  node scripts/test_nero_preview_lookups.js
   ═══════════════════════════════════════════════════════════════ */
'use strict';
const fs = require('fs');
const path = require('path');
const { JSDOM } = require('jsdom');

let pass = 0, fail = 0; const failures = [];
function assert(cond, name, extra) {
    if (cond) { pass++; console.log('  PASS', name); }
    else { fail++; failures.push(name + (extra ? ' — ' + extra : '')); console.log('  FAIL', name, extra || ''); }
}
function section(t) { console.log('\n== ' + t + ' =='); }

const JS = path.join(__dirname, '..', 'dashboard', 'static', 'js', 'embed');
const dom = new JSDOM('<!doctype html><div id="mount"></div>', { runScripts: 'outside-only' });
const win = dom.window;
win.NERO = { embed: {} };
win.eval(fs.readFileSync(path.join(JS, 'discord-markdown.js'), 'utf8'));
win.eval(fs.readFileSync(path.join(JS, 'nero', 'editor-preview.js'), 'utf8'));
const P = win.NeroPreview;
if (!P) { console.log('FAIL editor-preview.js did not expose NeroPreview'); process.exit(1); }

const ROLE = '300000000000000003';
const CHAN = '555555555555555555';
const LOOKUPS = { roles: { [ROLE]: { name: 'Gamer', color: '#57f287' } }, channels: { [CHAN]: { name: 'announcements' } } };
const TEXT = 'Hi <@&' + ROLE + '> see <#' + CHAN + '>';

function render(payload, options) {
    const mount = win.document.getElementById('mount');
    P.render(mount, payload, options || {});
    return mount;
}
const textOf = (node) => node.textContent.replace(/\s+/g, ' ');

section('names replace ids');
{
    let m = render({ content: TEXT }, { lookups: LOOKUPS });
    assert(/@Gamer/.test(textOf(m)) && /#announcements/.test(textOf(m)), 'message content', textOf(m));
    assert(!textOf(m).includes(ROLE) && !textOf(m).includes(CHAN), 'no raw id is left in the content');
    m = render({ embeds: [{ description: TEXT, fields: [{ name: 'n', value: TEXT }] }] }, { lookups: LOOKUPS });
    assert((textOf(m).match(/@Gamer/g) || []).length === 2, 'embed description and field value');
    m = render({ flags: 32768, components: [{ type: 10, content: TEXT }] }, { lookups: LOOKUPS });
    assert(/@Gamer/.test(textOf(m)) && /#announcements/.test(textOf(m)), 'a Components V2 text display', textOf(m));
}

section('fallbacks and isolation');
{
    let m = render({ content: TEXT });
    assert(textOf(m).includes(ROLE) && textOf(m).includes(CHAN), 'without lookups the ids show, as before');
    m = render({ content: '<@&999999999999999999>' }, { lookups: LOOKUPS });
    assert(textOf(m).includes('999999999999999999'), 'an id that is not listed stays an id');
    render({ content: TEXT }, { lookups: LOOKUPS });
    m = render({ content: TEXT }, {});
    assert(textOf(m).includes(ROLE) && !/@Gamer/.test(textOf(m)), 'names from one render do not leak into the next');
}

section('names are text, never markup');
{
    const evil = { roles: { [ROLE]: { name: '<img src=x onerror=alert(1)>', color: '#ff0000' } }, channels: { [CHAN]: { name: '<script>alert(1)</script>' } } };
    const m = render({ content: TEXT }, { lookups: evil });
    assert(!m.querySelector('img') && !m.querySelector('script'), 'a role or channel name cannot inject elements');
    assert(textOf(m).includes('<img src=x onerror=alert(1)>'), 'the name is shown literally');
    const styleTainted = { roles: { [ROLE]: { name: 'Gamer', color: 'red;background:url(javascript:1)' } }, channels: {} };
    const n = render({ content: '<@&' + ROLE + '>' }, { lookups: styleTainted });
    const span = n.querySelector('.dc-mention, [class*="mention"]');
    assert(!span || !/javascript/i.test(span.getAttribute('style') || ''), 'a hostile colour value does not reach a style attribute', span && span.getAttribute('style'));
}

console.log('\n' + pass + ' passed, ' + fail + ' failed');
if (fail) { console.log('\nFailures:'); failures.forEach(f => console.log(' - ' + f)); process.exit(1); }
