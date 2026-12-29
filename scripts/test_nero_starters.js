#!/usr/bin/env node
/* ═══════════════════════════════════════════════════════════════
   Nero message editor — starters (round 7).

   "New from starter" shows ready examples. Each one must be a
   document the editor can save without losing anything, in every
   format it offers itself in — so every starter here is built,
   written out as a template row, read back, and diffed.

   Two rules the catalogue itself has to keep:
     • the 40-component tree is developer data and is never offered;
     • a starter that the current format cannot carry is not offered
       in that format (an Embed cannot live in V2).

   Run:  node scripts/test_nero_starters.js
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
function eq(a, b) { return JSON.stringify(a) === JSON.stringify(b); }

const ROOT = path.join(__dirname, '..');
const NERO = path.join(ROOT, 'dashboard', 'static', 'js', 'embed', 'nero');
const FILES = [
    path.join(NERO, 'editor-doc.js'),
    path.join(NERO, 'editor-legacy.js'),
    path.join(NERO, 'editor-starters.js'),
];

const sandbox = { window: {}, console: console, JSON: JSON, Math: Math, String: String, Number: Number };
sandbox.window.window = sandbox.window;
// The editor's modules expect a browser-ish `window` at load.
vm.createContext(sandbox);
FILES.forEach(file => vm.runInContext(fs.readFileSync(file, 'utf8'), sandbox, { filename: file }));
const D = sandbox.window.NeroDoc;
const L = sandbox.window.NeroLegacy;
const S = sandbox.window.NeroStarters;

// The editor holds no fixture data: the page hands over its own server, its
// roles and its channels. These tests hand over three roles and two channels,
// the same way the page does at boot.
const GUILD = '1001';
D.setContext([{
    id: GUILD,
    name: 'Test server',
    roles: [
        { id: '2001', name: 'Member', color: '#87909f' },
        { id: '2002', name: 'Gamer', color: '#57F287' },
        { id: '2003', name: 'Announcements', color: '#FEE75C' },
    ],
    channels: [
        { id: '3001', name: 'welcome', type: 'text' },
        { id: '3002', name: 'announcements', type: 'announcement' },
    ],
}]);

if (!S) { console.log('FAIL editor-starters.js did not register window.NeroStarters'); process.exit(1); }

const FORMATS = ['classic', 'v2'];

// A document → the row a template would store → the document again.
function roundTrip(doc) {
    const legacy = L.toLegacy(doc);
    const back = L.fromLegacy(legacy, { guildId: GUILD });
    return { legacy: legacy, back: back, again: L.toLegacy(back.doc) };
}

// ── the catalogue ───────────────────────────────────────────────
section('the catalogue offers examples, not stress data');
const classic = S.list('classic').map(e => e.id);
const v2 = S.list('v2').map(e => e.id);
assert(eq(classic, ['role-panel', 'actions-menu', 'announcement-files']), 'classic offers three starters', str(classic));
assert(eq(v2, ['role-panel', 'actions-menu']), 'v2 offers the two that V2 can carry', str(v2));
assert(S.list('classic').every(e => e.note && e.note.length > 20), 'every starter says what it makes');
assert(S.list('classic').every(e => e.label && e.label.length <= 32), 'every starter has a short name');

function str(x) { return JSON.stringify(x); }

// ── every starter survives the round trip ──────────────────────
section('a starter is a document the editor can save unchanged');
['role-panel', 'actions-menu', 'announcement-files'].forEach(id => {
    S.list('classic').filter(e => e.id === id).forEach(entry => {
        FORMATS.filter(f => entry.formats.indexOf(f) !== -1).forEach(format => {
            const doc = S.build(id, GUILD, format);
            assert(!!doc && Array.isArray(doc.blocks) && doc.blocks.length > 0,
                `${id}/${format}: builds with blocks`);
            const trip = roundTrip(doc);
            assert(eq(trip.legacy, trip.again),
                `${id}/${format}: load → save is field-for-field equal`,
                str(trip.again).slice(0, 200));
            assert(trip.back.report.blocked !== true,
                `${id}/${format}: nothing in it blocks an overwrite`,
                str((trip.back.report.unmapped || []).filter(u => u.blocking)));
            assert((trip.back.report.unmapped || []).length === 0,
                `${id}/${format}: nothing is unmapped`,
                str(trip.back.report.unmapped));
        });
    });
});

// ── what each one actually contains ────────────────────────────
section('role panel');
const panel = S.build('role-panel', GUILD, 'classic');
const buttons = panel.blocks.filter(b => b.type === 'role_buttons')[0];
assert(!!buttons, 'role panel has a buttons block');
assert(buttons.buttons.length === 3, 'role panel seeds three buttons', String(buttons.buttons.length));
assert(buttons.buttons.every(b => b.roleId), 'every seeded button points at a real role of this server');
assert(buttons.buttons.every(b => D.guildById(GUILD).roles.some(r => r.id === b.roleId)),
    'the roles come from the editor\'s own role list');
assert(buttons.panel.requireConfirmation === true, 'the seeded panel asks for confirmation');
assert(panel.blocks[0].type === 'text' && panel.blocks[0].text.length > 20, 'it opens with a short intro');

section('actions menu');
const menu = S.build('actions-menu', GUILD, 'classic');
const menuBlock = menu.blocks.filter(b => b.type === 'action_menu')[0];
assert(!!menuBlock, 'actions menu has a menu block');
assert(menuBlock.options.length === 2, 'it seeds two options', String(menuBlock.options.length));
assert(menu.actionSets.length === 2, 'it carries two Action Sets inside the document', String(menu.actionSets.length));
assert(menuBlock.options.every(o => menu.actionSets.some(s => s.id === o.actionSetId)),
    'every option points at a set that travels with it');
const legacyMenu = L.toLegacy(menu);
assert(eq((legacyMenu.action_sets || []).map(s => s.id), menu.actionSets.map(s => s.id)),
    'the sets land in the row as action_sets');
assert((legacyMenu.action_sets || []).every(s => !s.guild_id), 'the sets stay portable (no guild_id)');
assert((legacyMenu.action_select_menus || []).length === 1
    && (legacyMenu.action_select_menus[0].options || []).length === 2,
    'the row holds one menu with two options');

section('announcement with files');
const announcement = S.build('announcement-files', GUILD, 'classic');
assert(announcement.blocks.some(b => b.type === 'embed'), 'it has an embed');
assert(announcement.blocks.some(b => b.type === 'attachments'), 'it has a files block');
const filesBlock = announcement.blocks.filter(b => b.type === 'attachments')[0];
assert(filesBlock.files.length === 0, 'the files block starts empty, so no invented file is attached');
const annLegacy = L.toLegacy(announcement);
assert(annLegacy.embeds.length === 1 && annLegacy.embeds[0].title, 'the embed keeps its title in the row');

// ── format guards ──────────────────────────────────────────────
section('a starter is not offered where the format cannot carry it');
assert(S.entry('announcement-files').formats.indexOf('v2') === -1, 'the embed example is classic-only');
assert(S.build('no-such-starter', GUILD, 'classic') === null, 'an unknown id builds nothing');

// ── summary ────────────────────────────────────────────────────
console.log('\n' + (fail ? 'FAIL' : 'OK') + ': ' + pass + ' passed, ' + fail + ' failed');
if (fail) { failures.forEach(f => console.log('  · ' + f)); process.exit(1); }
