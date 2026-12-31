#!/usr/bin/env node
/* ═══════════════════════════════════════════════════════════════
   Nero message editor — pasted-JSON import.

   The contract: an import either gives the editor a document that has
   content, or it is rejected with a reason and nothing else changes.
   It must never hand back an empty document (the caller would replace
   the user's draft with it) and it must never claim success for one.

   Data only — no DOM, no server.   Run:  node scripts/test_nero_import.js
   ═══════════════════════════════════════════════════════════════ */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let pass = 0, fail = 0; const failures = [];
function assert(cond, name, extra) {
    if (cond) { pass++; console.log('  PASS', name); }
    else { fail++; failures.push(name + (extra ? ' — ' + extra : '')); console.log('  FAIL', name, extra || ''); }
}
function section(t) { console.log('\n== ' + t + ' =='); }

const NERO = path.join(__dirname, '..', 'dashboard', 'static', 'js', 'embed', 'nero');
const sandbox = { window: {}, console: console, JSON: JSON, Math: Math, String: String, Number: Number };
sandbox.window.window = sandbox.window;
vm.createContext(sandbox);
for (const file of ['editor-doc.js', 'editor-legacy.js']) {
    vm.runInContext(fs.readFileSync(path.join(NERO, file), 'utf8'), sandbox, { filename: file });
}
const L = sandbox.window.NeroLegacy;
if (!L || !L.importText) { console.log('FAIL editor-legacy.js does not expose importText'); process.exit(1); }

const ROLE = '900000000000000003';
const imp = (value) => L.importText(typeof value === 'string' ? value : JSON.stringify(value), { guildId: '1' });
const types = (r) => r.doc.blocks.map(b => b.type);

section('rejections say why and import nothing');
{
    let r = imp('');
    assert(!r.ok && /empty/i.test(r.error), 'empty box is rejected', r.error);
    r = imp('   \n ');
    assert(!r.ok && /empty/i.test(r.error), 'whitespace is rejected');
    r = imp('{"content": "x",');
    assert(!r.ok && /^Invalid JSON/.test(r.error), 'malformed JSON names the problem', r.error);
    r = imp('"just text"');
    assert(!r.ok, 'a bare string is rejected');
    r = imp('5');
    assert(!r.ok, 'a number is rejected');
    r = imp('null');
    assert(!r.ok, 'null is rejected');
    r = imp('[]');
    assert(!r.ok && /empty/i.test(r.error), 'an empty list is rejected', r.error);
    r = imp('[1, 2]');
    assert(!r.ok && /embed objects/.test(r.error), 'a list of non-objects is rejected', r.error);
    r = imp({ foo: 1 });
    assert(!r.ok && /foo/.test(r.error), 'unknown keys are rejected and listed', r.error);
    r = imp({});
    assert(!r.ok && /empty/.test(r.error), 'an empty object is rejected', r.error);
    r = imp({ content: '', embeds: [] });
    assert(!r.ok && /Nothing could be imported/.test(r.error), 'a message with nothing in it is rejected', r.error);
    r = imp({ backups: [{ name: 'b', messages: [{ data: { content: 'x' } }] }] });
    assert(!r.ok && /backup/i.test(r.error), 'a Discohook backup is rejected with an explanation', r.error);
    r = imp({ messages: [] });
    assert(!r.ok, 'an export with no messages is rejected');
}

section('Components V2 is refused, never imported as empty');
{
    let r = imp({ flags: 32768, components: [{ type: 17, components: [{ type: 10, content: 'v2 text' }] }] });
    assert(!r.ok && /Components V2/.test(r.error) && /not changed/.test(r.error), 'a V2 payload with the flag is refused', r.error);
    r = imp({ components: [{ type: 10, content: 'no flag' }] });
    assert(!r.ok && /Components V2/.test(r.error), 'a V2 payload without the flag is refused too', r.error);
    r = imp({ flags: 32768, components: [] });
    assert(!r.ok, 'the V2 flag alone is refused');
}

section('every supported shape imports');
{
    let r = imp({ content: 'hello', embeds: [{ title: 'T', description: 'D' }] });
    assert(r.ok && eqArr(types(r), ['text', 'embed']), 'a Discord message (content + embed)', JSON.stringify(r.ok && types(r)));
    r = imp({ title: 'Only an embed', description: 'body', color: 16711680 });
    assert(r.ok && eqArr(types(r), ['embed']) && r.kind === 'embed', 'a single embed object', JSON.stringify(r.ok && types(r)));
    r = imp([{ title: 'a' }, { title: 'b' }]);
    assert(r.ok && eqArr(types(r), ['embed', 'embed']) && r.kind === 'embeds', 'a list of embeds', JSON.stringify(r.ok && types(r)));
    r = imp({ messages: [{ data: { content: 'one', embeds: [{ title: 'e' }] } }] });
    assert(r.ok && eqArr(types(r), ['text', 'embed']) && r.kind === 'discohook' && !r.warnings.length, 'a Discohook export with one message');
    r = imp({ messages: [{ data: { content: 'one' } }, { data: { content: 'two' } }] });
    assert(r.ok && /first of 2/.test(r.warnings[0]) && r.doc.blocks[0].text === 'one', 'two messages import the first and say so', JSON.stringify(r.warnings));
    r = imp({ data: { content: 'wrapped' } });
    assert(r.ok && r.doc.blocks[0].text === 'wrapped' && r.kind === 'discohook', 'a Discohook {data} wrapper');
    r = imp({ message: { content: 'inside message' } });
    assert(r.ok && r.doc.blocks[0].text === 'inside message', 'a {message} wrapper');
    r = imp({ schema_version: 'nero-studio-v1', content: 'tpl', embeds: [{ title: 'T' }], buttons: [], select_menus: [] });
    assert(r.ok && r.kind === 'studio' && eqArr(types(r), ['text', 'embed']), 'a saved template (studio JSON)');
    r = imp({ username: 'Bot', avatar_url: 'https://x/y.png', content: 'webhook shape', embeds: [] });
    assert(r.ok && r.doc.blocks[0].text === 'webhook shape', 'a webhook-shaped payload keeps its content');
}

section('code fences from chat or docs are removed');
{
    const body = '{"content":"fenced"}';
    let r = imp('```json\n' + body + '\n```');
    assert(r.ok && r.doc.blocks[0].text === 'fenced', '```json fence');
    r = imp('```\n' + body + '\n```');
    assert(r.ok && r.doc.blocks[0].text === 'fenced', 'a fence with no language');
    r = imp('```json ' + body + '```');
    assert(r.ok && r.doc.blocks[0].text === 'fenced', 'a one-line fence');
    r = imp('\uFEFF  ' + body + '  ');
    assert(r.ok, 'a byte-order mark and spaces are tolerated');
    assert(L.stripCodeFence(body) === body, 'plain JSON is left alone');
}

section('buttons in a Discord message are not lost');
{
    const msg = { content: 'hi', embeds: [{ title: 'T' }], components: [{ type: 1, components: [
        { type: 2, style: 1, label: 'Go', custom_id: 'rr_' + ROLE + '_0_0' }] }] };
    const r = imp(msg);
    assert(r.ok && types(r).indexOf('role_buttons') >= 0, 'the row becomes a role-buttons block (it used to survive only as hidden "kept" data)', JSON.stringify(r.ok && types(r)));
    const plain = imp({ content: 'no rows', embeds: [{ title: 'T' }] });
    assert(plain.ok && eqArr(types(plain), ['text', 'embed']), 'a message without rows still takes the template reader');
}

section('property: an accepted import always has content');
{
    const junk = [
        {}, [], [{}], [[]], { embeds: [] }, { embeds: [{}] }, { embeds: [null] }, { content: '' },
        { content: ' ', embeds: [{}] }, { messages: [{}] }, { messages: [null] }, { messages: [{ data: {} }] },
        { data: {} }, { data: { data: {} } }, { message: {} }, { components: [] }, { components: [{}] },
        { components: [{ type: 1, components: [] }] }, { buttons: [] }, { select_menus: [] },
        { schema_version: 'nero-studio-v1' }, { schema_version: 'nero-studio-v1', content: '', embeds: [] },
        { foo: [1, 2, 3] }, { title: '' }, { fields: [] }, { description: '' },
    ];
    let bad = 0;
    junk.forEach(value => {
        let r;
        try { r = imp(value); } catch (error) { bad++; console.log('  THROW', JSON.stringify(value), error.message); return; }
        if (r.ok && !r.doc.blocks.length) { bad++; console.log('  EMPTY-OK', JSON.stringify(value)); }
        if (!r.ok && !r.error) { bad++; console.log('  NO-REASON', JSON.stringify(value)); }
    });
    assert(bad === 0, 'no junk shape is accepted as an empty document, throws, or is rejected without a reason (' + junk.length + ' shapes)');
}

section('the editor can re-import what it exports');
{
    const D = sandbox.window.NeroDoc;
    const doc = D.newDocument('1', 'classic');
    doc.blocks.push(D.makeBlock('text', { text: 'hello' }));
    const embed = D.makeBlock('embed'); embed.title = 'T'; embed.description = 'D'; doc.blocks.push(embed);
    const rows = D.makeBlock('role_buttons');
    rows.buttons.push(Object.assign(D.makeBlock('role_buttons').buttons[0] || {}, { label: 'Gamer', roleId: ROLE, color: 'green' }));
    doc.blocks.push(rows);
    const back = imp(D.toPayload(doc));
    assert(back.ok && eqArr(types(back), ['text', 'embed', 'role_buttons']), 'a classic "Discord payload" export imports back', JSON.stringify(back.ok ? types(back) : back.error));
    assert(back.ok && back.doc.blocks[0].text === 'hello' && back.doc.blocks[1].title === 'T', 'text and embed survive the round trip');
    assert(back.ok && back.doc.blocks[2].buttons.length === 1 && back.doc.blocks[2].buttons[0].roleId === ROLE, 'the button keeps its role');

    const v2 = D.newDocument('1', 'v2');
    v2.blocks.push(D.makeBlock('text', { text: 'v2 text' }));
    const refused = imp(D.toPayload(v2));
    assert(!refused.ok && /Components V2/.test(refused.error), 'the editor\u2019s own V2 export is refused clearly, not imported as an empty message', refused.error);
}

function eqArr(a, b) { return JSON.stringify(a) === JSON.stringify(b); }

console.log('\n' + pass + ' passed, ' + fail + ' failed');
if (fail) {
    console.log('\nFailures:');
    failures.forEach(f => console.log(' - ' + f));
    process.exit(1);
}
