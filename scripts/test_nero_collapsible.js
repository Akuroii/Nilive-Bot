#!/usr/bin/env node
'use strict';
/*
 * Focused wire-format regression tests for Discord Components V2 Collapsible.
 * Run: node scripts/test_nero_collapsible.js
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let pass = 0, fail = 0;
function assert(ok, message) {
    if (ok) { pass += 1; console.log('PASS', message); }
    else { fail += 1; console.error('FAIL', message); }
}
const ROOT = path.join(__dirname, '..');
const sandbox = { window: {}, console, JSON, Math, String, Number };
sandbox.window.window = sandbox.window;
vm.createContext(sandbox);
const docPath = path.join(ROOT, 'dashboard/static/js/embed/nero/editor-doc.js');
vm.runInContext(fs.readFileSync(docPath, 'utf8'), sandbox, { filename: docPath });
const D = sandbox.window.NeroDoc;

function v2Doc(blocks) {
    return {
        schema: 1, id: 'collapsible-test', guildId: '1001',
        format: 'v2', blocks, actionSets: [], target: { channelId: '', note: '' },
    };
}
function text(value) { return D.makeBlock('text', { text: value }); }
function collapsible(children, overrides) {
    return D.makeBlock('collapsible', Object.assign({
        label: 'Release notes', open: true, children,
    }, overrides || {}));
}

const payload = D.toPayload(v2Doc([
    collapsible([text('First item'), D.makeBlock('separator')]),
]));
const node = payload.components[0];
assert(node.type === 24, 'serializes Collapsible as Discord component type 24');
assert(Array.isArray(node.items) && node.items.length === 1, 'serializes the required items array');
assert(node.items[0].label === 'Release notes', 'places label on the item');
assert(node.items[0].expanded === true, 'maps the editor open state to expanded');
assert(node.items[0].components.map(x => x.type).join(',') === '10,14',
    'serializes supported child components inside the item');
assert(payload.allowed_mentions && Array.isArray(payload.allowed_mentions.parse) &&
    payload.allowed_mentions.parse.length === 0, 'disables implicit mention parsing in V2');
assert(D.v2Budget(payload).components === 3,
    'counts the Collapsible and its children, but not the item wrapper');

const longLabel = 'x'.repeat(120);
const limited = D.toPayload(v2Doc([collapsible([text('ok')], { label: longLabel })]));
assert(limited.components[0].items[0].label.length === 100, 'caps item labels at 100 characters');

const fortyChildren = Array.from({ length: 39 }, (_, i) => text('item ' + i));
const fortyDoc = v2Doc([collapsible(fortyChildren)]);
const fortyPayload = D.toPayload(fortyDoc);
assert(D.v2Budget(fortyPayload).components === 40, 'counts exactly 40 components including item children');
const fortyOneDoc = v2Doc([collapsible([...fortyChildren, text('item 40')])]);
const fortyOneIssues = D.validate(fortyOneDoc);
assert(fortyOneIssues.some(x => x.severity === 'error' && /40/.test(x.message)),
    'blocks a message with 41 total components');

const nested = collapsible([collapsible([text('nested')])]);
const nestedIssues = D.validate(v2Doc([nested]));
assert(nestedIssues.some(x => x.severity === 'error' && /collapsible/i.test(x.message)),
    'rejects a Collapsible nested inside another Collapsible');

const forbidden = collapsible([D.makeBlock('container', { children: [text('inside')] })]);
const forbiddenIssues = D.validate(v2Doc([forbidden]));
assert(forbiddenIssues.some(x => x.severity === 'error' && /collapsible can only contain/i.test(x.message)),
    'rejects a Container as a Collapsible item child');

const legalInContainer = D.makeBlock('container', {
    children: [collapsible([text('inside container')])],
});
const legalIssues = D.validate(v2Doc([legalInContainer]));
assert(!legalIssues.some(x => x.severity === 'error' && /collapsible may only sit/i.test(x.message)),
    'allows a Collapsible directly inside a Container');

console.log('\n' + pass + ' passed, ' + fail + ' failed');
process.exitCode = fail ? 1 : 0;
