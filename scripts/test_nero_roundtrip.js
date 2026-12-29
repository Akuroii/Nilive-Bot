#!/usr/bin/env node
/* ═══════════════════════════════════════════════════════════════
   Nero message editor — "templates must survive" (round 6).

   A template row lives in `embed_templates.data`. Loading it in the
   new editor and pressing Save must write back the SAME row, field
   by field, including keys the editor has no input for, keys nobody
   knows about, and the exact shape the row was stored in (bare embed
   vs full document, number vs colour name, object vs string author).

   Every fixture below is a row as the database holds it. The test
   loads it, writes it straight back out, and diffs leaf by leaf.

   Run:  node scripts/test_nero_roundtrip.js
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
const DOC_PATH = path.join(ROOT, 'dashboard', 'static', 'js', 'embed', 'nero', 'editor-doc.js');
const LEGACY_PATH = path.join(ROOT, 'dashboard', 'static', 'js', 'embed', 'nero', 'editor-legacy.js');

const sandbox = { window: {}, console: console, JSON: JSON, Math: Math, String: String, Number: Number };
sandbox.window.window = sandbox.window;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(DOC_PATH, 'utf8'), sandbox, { filename: DOC_PATH });
vm.runInContext(fs.readFileSync(LEGACY_PATH, 'utf8'), sandbox, { filename: LEGACY_PATH });
const D = sandbox.window.NeroDoc;
const L = sandbox.window.NeroLegacy;

if (!L.diffLegacy) { console.log('FAIL editor-legacy.js does not expose diffLegacy'); process.exit(1); }

// ── rows as the database holds them ─────────────────────────────
function studioRow() {
    return {
        schema_version: 'nero-studio-v1',
        exported_at: '2026-02-11T09:30:00.000Z',
        content: 'Pick your roles below.',
        embeds: [{
            title: 'Roles',
            url: 'https://example.com/roles',
            description: 'Choose what you want.',
            color: 0x7c5cbf,
            timestamp: '2026-02-11T09:30:00.000Z',
            author: {
                name: 'Nero',
                url: 'https://example.com/nero',
                icon_url: 'https://cdn.example/author.png',
                proxy_icon_url: 'https://proxy.example/author.png',
            },
            footer: { text: 'Nero', icon_url: 'https://cdn.example/footer.png' },
            image: { url: 'https://cdn.example/big.png' },
            thumbnail: { url: 'https://cdn.example/thumb.png' },
            fields: [
                { name: 'Rules', value: 'Be kind', inline: true },
                { name: 'Support', value: 'Open a ticket', inline: false },
            ],
            custom_border: 'glow',
        }],
        buttons: [{
            id: 'btn_a', label: 'Gamer', role_id: '2002', color: 'green',
            emoji: '🎮', booster_only: false, required_role_id: null, expiry_days: 0,
            we_had_an_extra_key: [1, 2, 3],
        }],
        select_menus: [{
            id: 'sel_a',
            placeholder: 'Pick a colour',
            min_values: 2,
            max_values: 3,
            options: [
                {
                    id: 'opt_a', label: 'Pink', role_id: '2004', description: 'Loud',
                    emoji: '🌸', booster_only: false, required_role_id: null, expiry_days: 0,
                },
                {
                    id: 'opt_b', label: 'Blue', role_id: '2006', description: '',
                    emoji: '', booster_only: true, required_role_id: '2001', expiry_days: 7,
                },
            ],
        }],
        panel_config: { exclusive: 1, max_roles: 3, require_confirmation: true, theme: 'dark' },
        action_select_menus: [{
            id: 'act_a',
            placeholder: 'What next?',
            min_values: 1,
            max_values: 2,
            options: [
                { value: 'opt_help', label: 'Help', action_set_id: 'set_help', description: 'Open help' },
            ],
        }],
        action_sets: [{
            id: 'set_help',
            name: 'Help',
            actions: [{
                type: 'send_message', message: 'Here to help.', public: true,
                allow_role_mentions: false, colour: 'blurple',
            }],
        }],
        row_owner_note: 'do not lose me',
    };
}

// /embed_create rows: author/footer/image/thumbnail are plain strings and the
// colour may be a word the bot understands.
function embedCreateRow() {
    return {
        title: 'Welcome',
        description: 'Read the rules.',
        color: 'blurple',
        author: 'Nero',
        footer: 'Nero • 2026',
        image: 'https://cdn.example/big.png',
        thumbnail: 'https://cdn.example/thumb.png',
        url: 'https://example.com/welcome',
        timestamp: '2026-01-02T03:04:05Z',
        fields: [{ name: 'Rules', value: '#1 be kind', inline: true }],
    };
}

function shopRow() {
    return {
        content: '**{{product.name}}** — {{product.price}}',
        embeds: [{
            title: '{{product.name}}',
            description: 'Now only {{product.price}} (was {{product.old_price}}).',
            color: 0x2ecc71,
            footer: { text: '{{shop.name}}' },
            image: { url: '{{product.image}}' },
            fields: [{ name: 'Stock', value: '{{product.stock}} left', inline: true }],
        }],
        buttons: [{
            id: 'btn_buy', label: 'Buy {{product.name}}', role_id: '', color: 'link',
            url: '{{product.link}}', does: 'link', emoji: '',
            booster_only: false, required_role_id: null, expiry_days: 0,
        }],
        select_menus: [],
        panel_config: { exclusive: 0, max_roles: 0, require_confirmation: false },
    };
}

function linkButtonsRow() {
    return {
        content: '',
        embeds: [{
            title: 'Links',
            description: 'Everything useful in one place.',
            color: 0x95a5a6,
        }],
        buttons: [
            { id: 'btn_docs', label: 'Docs', role_id: '', color: 'link', url: 'https://example.com/docs', does: 'link' },
            { id: 'btn_vote', label: 'Vote', role_id: '', color: 'link', url: 'https://example.com/vote', does: 'link' },
        ],
        select_menus: [],
        panel_config: { exclusive: 0, max_roles: 0, require_confirmation: false },
    };
}

function selectRow() {
    return {
        content: 'Choose two or three colours.',
        embeds: [],
        buttons: [],
        select_menus: [{
            id: 'sel_colour',
            placeholder: 'Colours',
            min_values: 2,
            max_values: 3,
            options: [
                { id: 'o1', label: 'Red', role_id: '3001' },
                { id: 'o2', label: 'Green', role_id: '3002' },
                { id: 'o3', label: 'Blue', role_id: '3003' },
            ],
        }],
        panel_config: { exclusive: 0, max_roles: 0, require_confirmation: false },
    };
}

function actionMenuRow() {
    return {
        content: '',
        embeds: [],
        buttons: [],
        select_menus: [],
        panel_config: { exclusive: 0, max_roles: 0, require_confirmation: false },
        action_select_menus: [{
            id: 'act_next',
            placeholder: 'What next?',
            min_values: 1,
            max_values: 1,
            row_index: 0,
            options: [
                { value: 'help', label: 'Help', action_set_id: 'set_help' },
                { value: 'shop', label: 'Shop', action_set_id: 'set_shop', emoji: '🛒' },
            ],
        }],
        action_sets: [
            {
                id: 'set_help',
                name: 'Help',
                actions: [{ type: 'send_message', message: 'Here to help.', public: true, allow_role_mentions: false }],
            },
            {
                id: 'set_shop',
                name: 'Shop',
                actions: [
                    { type: 'send_message', message: 'Shop: {{product.link}}', public: false, allow_role_mentions: true },
                ],
            },
        ],
    };
}

const ROWS = [
    { name: 'studio template (wrapped)', row: studioRow(), shape: 'wrapped' },
    { name: 'flat single-embed row', row: embedCreateRow(), shape: 'flat' },
    { name: 'shop template with {{product.*}} tokens', row: shopRow(), shape: 'wrapped' },
    { name: 'link buttons', row: linkButtonsRow(), shape: 'wrapped' },
    { name: 'select with min/max', row: selectRow(), shape: 'wrapped' },
    { name: 'action menus with portable Action Sets', row: actionMenuRow(), shape: 'wrapped' },
];

// ── leaf paths, so failures name the field ─────────────────────
function leafPaths(value, prefix, out) {
    out = out || []; prefix = prefix || '';
    if (Array.isArray(value)) {
        value.forEach((item, i) => leafPaths(item, prefix + '[' + i + ']', out));
        if (!value.length) out.push(prefix);
        return out;
    }
    if (value && typeof value === 'object') {
        const keys = Object.keys(value);
        keys.forEach(key => leafPaths(value[key], prefix ? prefix + '.' + key : key, out));
        if (!keys.length) out.push(prefix);
        return out;
    }
    out.push(prefix);
    return out;
}
function pick(doc, at) {
    return at.split(/\.|\[|\]/).filter(Boolean)
        .reduce((acc, key) => (acc === undefined ? undefined : acc[key]), doc);
}

// ═══════════════════════════════════════════════════════════════
ROWS.forEach(spec => {
    section(spec.name);
    const loaded = L.fromLegacy(spec.row, { guildId: '1001', row: spec.row, shape: spec.shape });
    assert(!!loaded.doc, 'row loads');
    if (!loaded.doc) return;
    assert(loaded.report.diff.length === 0, 'unchanged round trip has no differences',
        JSON.stringify(loaded.report.diff.slice(0, 6)));
    assert(loaded.doc.legacyShape === spec.shape, 'row shape remembered: ' + spec.shape,
        loaded.doc.legacyShape);

    const out = L.toLegacy(loaded.doc);
    assert(eq(out, spec.row), 'row comes back byte-identical');

    const before = leafPaths(spec.row), after = leafPaths(out);
    const missing = before.filter(p => after.indexOf(p) === -1);
    assert(missing.length === 0, 'every field is still there (' + before.length + ' leaves)',
        missing.slice(0, 8).join(', '));
    const changed = before.filter(p => eq(pick(spec.row, p), pick(out, p)) === false);
    assert(changed.length === 0, 'every field kept its value', changed.slice(0, 8).join(', '));

    const again = L.toLegacy(L.fromLegacy(out, { guildId: '1001', row: out, shape: spec.shape }).doc);
    assert(eq(again, out), 'second save is identical (no drift)');
});

// ═══════════════════════════════════════════════════════════════
section('editing one field touches nothing else');
{
    const row = studioRow();
    const loaded = L.fromLegacy(row, { guildId: '1001', row: row, shape: 'wrapped' });
    const embed = loaded.doc.blocks.filter(b => b.type === 'embed')[0];
    embed.title = 'Roles (2026)';
    const out = L.toLegacy(loaded.doc);
    const diffs = L.diffLegacy(row, out).map(d => d.path);
    assert(eq(diffs, ['embeds[0].title']), 'only the edited title changes', JSON.stringify(diffs));
    assert(out.embeds[0].url === 'https://example.com/roles', 'title URL survives an edit to the title');
    assert(out.embeds[0].timestamp === '2026-02-11T09:30:00.000Z', 'timestamp survives');
    assert(out.embeds[0].author.url === 'https://example.com/nero', 'author URL survives');
    assert(out.embeds[0].author.proxy_icon_url === 'https://proxy.example/author.png',
        'author proxy icon survives');
    assert(out.embeds[0].custom_border === 'glow', 'unknown embed key survives');
    assert(out.row_owner_note === 'do not lose me', 'unknown row key survives');
    assert(out.buttons[0].we_had_an_extra_key.length === 3, 'unknown button key survives');
    assert(out.panel_config.theme === 'dark', 'unknown panel key survives');
    assert(out.action_sets[0].actions[0].colour === 'blurple', 'unknown action key survives');
}

section('editing a field that has no input yet');
{
    const row = embedCreateRow();
    const loaded = L.fromLegacy(row, { guildId: '1001', row: row, shape: 'flat' });
    const embed = loaded.doc.blocks.filter(b => b.type === 'embed')[0];
    assert(embed.titleUrl === 'https://example.com/welcome', 'title URL loads into its own field', embed.titleUrl);
    assert(embed.authorUrl === '', 'string author has no URL');
    assert(embed.timestamp === '2026-01-02T03:04:05Z', 'timestamp loads into its own field');
    embed.authorUrl = 'https://example.com/nero';
    const out = L.toLegacy(loaded.doc);
    assert(out.author.name === 'Nero', 'author name kept when a URL is added', JSON.stringify(out.author));
    assert(out.author.url === 'https://example.com/nero', 'author URL written');
    assert(out.color === 'blurple', 'colour name kept: ' + JSON.stringify(out.color));
    assert(out.footer === 'Nero • 2026', 'string footer kept');
    assert(out.image === 'https://cdn.example/big.png', 'string image kept');
}

section('a row that cannot be written back is flagged, not silently saved');
{
    // Discord allows 10 embeds; a row with 11 loses one on the way through.
    const row = studioRow();
    for (let i = 0; i < 10; i += 1) row.embeds.push({ title: 'extra ' + i, description: 'x' });
    const loaded = L.fromLegacy(row, { guildId: '1001', row: row, shape: 'wrapped' });
    assert(loaded.report.diff.length > 0, 'the unavoidable difference is listed',
        JSON.stringify(loaded.report.diff.map(d => d.path)));
    assert(loaded.report.blocked === true, 'the load is marked as must-not-overwrite');
    assert(loaded.report.diff.some(d => /^embeds\[10\]/.test(d.path)),
        'the diff names the embed that would go', JSON.stringify(loaded.report.diff.map(d => d.path)));
    assert(L.toLegacy(loaded.doc).embeds.length === 10, 'the extra embed is really not carried');

    // An Action Set action the editor cannot edit is a loss too.
    const sets = actionMenuRow();
    sets.action_sets[0].actions.push({ type: 'add_role', role_id: '2002' });
    const setLoad = L.fromLegacy(sets, { guildId: '1001', row: sets, shape: 'wrapped' });
    assert(setLoad.report.blocked === true, 'an action type we cannot edit blocks the overwrite');
    assert(setLoad.report.unmapped.some(u => /action_set/.test(u.where)),
        'and is explained in the unmapped list');
}

section('a row with an unused Action Set is flagged');
{
    const row = actionMenuRow();
    row.action_sets.push({ id: 'set_unused', name: 'Unused', actions: [
        { type: 'send_message', message: 'nobody calls me', public: false, allow_role_mentions: false },
    ] });
    const loaded = L.fromLegacy(row, { guildId: '1001', row: row, shape: 'wrapped' });
    assert(loaded.report.blocked === true, 'the overwrite is blocked, not silent');
    assert(loaded.report.unmapped.some(u => /action_sets\[set_unused\]/.test(u.where)),
        'the unused set is named', JSON.stringify(loaded.report.unmapped.map(u => u.where)));
    const out = L.toLegacy(loaded.doc);
    assert(out.action_sets.length === 2, 'only the sets a menu uses are written back');
}

section('a clean row is not flagged');
{
    ROWS.forEach(spec => {
        const loaded = L.fromLegacy(spec.row, { guildId: '1001', row: spec.row, shape: spec.shape });
        assert(loaded.report.blocked === false, spec.name + ' can be overwritten safely');
    });
}

section('nothing unknown is reported as lost');
{
    const row = studioRow();
    const loaded = L.fromLegacy(row, { guildId: '1001', row: row, shape: 'wrapped' });
    assert(loaded.report.unmapped.length === 0, 'no unmapped entries for a real row',
        JSON.stringify(loaded.report.unmapped));
    const where = loaded.report.kept.map(k => k.where);
    assert(where.indexOf('row_owner_note') !== -1, 'unknown row key is listed as kept');
    assert(where.indexOf('embeds[0].custom_border') !== -1, 'unknown embed key is listed as kept');
    assert(where.indexOf('buttons[0].we_had_an_extra_key') !== -1, 'unknown button key is listed as kept');
    assert(where.indexOf('panel_config.theme') === -1, 'panel extras are not even needed as a warning');
}

// ═══════════════════════════════════════════════════════════════
console.log('\n' + pass + ' passed, ' + fail + ' failed');
if (fail) {
    console.log('\nFailures:');
    failures.forEach(f => console.log(' - ' + f));
    process.exit(1);
}
