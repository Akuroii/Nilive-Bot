#!/usr/bin/env node
/* ═══════════════════════════════════════════════════════════════
   Nero message editor — legacy document bridge (parity round 2).

   The new editor must be a drop-in replacement for /embed-builder:
   a template saved there has to open here, and a template saved here
   has to open there, with nothing lost. That is a data contract, so
   it is tested as data — no DOM, no server.

   Run:  node scripts/test_nero_legacy.js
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
const EQ = eq;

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

if (!D) { console.log('FAIL editor-doc.js did not expose NeroDoc'); process.exit(1); }
if (!L) { console.log('FAIL editor-legacy.js did not expose NeroLegacy'); process.exit(1); }

// ── the fixture: exactly what the old editor saves ──────────────
function legacyFixture() {
    return {
        schema_version: 'nero-studio-v1',
        content: 'Pick your roles below.\nRead the rules first.',
        embeds: [{
            title: 'Roles',
            description: 'Choose what you want.',
            color: 0x7c5cbf,
            author: { name: 'Nero', icon_url: 'https://cdn.example/author.png' },
            footer: { text: 'Nero', icon_url: 'https://cdn.example/footer.png' },
            image: { url: 'https://cdn.example/big.png' },
            thumbnail: { url: 'https://cdn.example/thumb.png' },
            fields: [
                { name: 'Rules', value: 'Be kind', inline: true },
                { name: 'Support', value: 'Open a ticket', inline: false },
            ],
        }],
        buttons: [
            {
                id: 'btn_a', label: 'Gamer', role_id: '2002', color: 'green',
                emoji: '🎮', booster_only: false, required_role_id: null, expiry_days: 0,
            },
            {
                id: 'btn_b', label: 'Booster', role_id: '2005', color: 'red',
                emoji: '<:gem:123456789012345678>', booster_only: true,
                required_role_id: '2001', expiry_days: 30,
            },
        ],
        select_menus: [{
            id: 'sel_a',
            placeholder: 'Pick a colour',
            min_values: 1,
            max_values: 2,
            options: [
                {
                    id: 'opt_a', label: 'Pink', role_id: '2004', description: 'Loud',
                    emoji: '🌸', booster_only: false, required_role_id: null, expiry_days: 0,
                },
            ],
        }],
        panel_config: { exclusive: 1, max_roles: 3, require_confirmation: true },
        action_select_menus: [{
            id: 'act_a',
            placeholder: 'What next?',
            min_values: 1,
            max_values: 1,
            options: [
                { value: 'opt_help', label: 'Help', action_set_id: 'set_help', description: 'Open help' },
            ],
        }],
        action_sets: [{
            id: 'set_help',
            name: 'Help',
            actions: [{
                type: 'send_message', message: 'Here to help.', public: true, allow_role_mentions: false,
            }],
        }],
    };
}

// Every field the old editor always writes (its save route stores the
// document as given; the JSON export writes these defaults). Comparing
// canonical forms keeps the test about MEANING, not key order.
function canonLegacy(leg) {
    const buttons = (leg.buttons || []).map(b => {
        const out = {
            id: b.id,
            label: b.label || 'Role',
            role_id: String(b.role_id || ''),
            color: b.color || 'blurple',
            emoji: b.emoji || '',
            booster_only: !!b.booster_only,
            required_role_id: b.required_role_id || null,
            expiry_days: parseInt(b.expiry_days, 10) || 0,
        };
        if (b.url) out.url = b.url;
        return out;
    });
    const out = {
        content: leg.content || '',
        embeds: leg.embeds || [],
        buttons: buttons,
        select_menus: (leg.select_menus || []).map(s => ({
            id: s.id,
            placeholder: s.placeholder,
            min_values: s.min_values === undefined ? 1 : s.min_values,
            max_values: s.max_values === undefined ? 1 : s.max_values,
            options: (s.options || []).map(o => ({
                id: o.id,
                label: o.label || 'Role Option',
                role_id: String(o.role_id || ''),
                description: o.description || '',
                emoji: o.emoji || '',
                booster_only: !!o.booster_only,
                required_role_id: o.required_role_id || null,
                expiry_days: parseInt(o.expiry_days, 10) || 0,
            })),
        })),
        panel_config: {
            exclusive: leg.panel_config && leg.panel_config.exclusive ? 1 : 0,
            max_roles: (leg.panel_config && parseInt(leg.panel_config.max_roles, 10)) || 0,
            require_confirmation: !!(leg.panel_config && leg.panel_config.require_confirmation),
        },
    };
    if ((leg.action_select_menus || []).length) {
        out.action_select_menus = leg.action_select_menus.map(m => ({
            id: m.id,
            placeholder: m.placeholder,
            min_values: m.min_values === undefined ? 1 : m.min_values,
            max_values: m.max_values === undefined ? 1 : m.max_values,
            options: (m.options || []).map(o => {
                const opt = { value: o.value, label: o.label, action_set_id: o.action_set_id };
                if (o.description) opt.description = o.description;
                if (o.emoji) opt.emoji = o.emoji;
                return opt;
            }),
        }));
        const referenced = {};
        out.action_select_menus.forEach(m => m.options.forEach(o => {
            if (o.action_set_id) referenced[o.action_set_id] = true;
        }));
        out.action_sets = (leg.action_sets || [])
            .filter(s => referenced[s.id])
            .map(s => ({
                id: s.id,
                name: s.name,
                actions: (s.actions || []).map(a => ({
                    type: 'send_message',
                    message: a.message || '',
                    public: !!a.public,
                    allow_role_mentions: !!a.allow_role_mentions,
                })),
            }));
    }
    return out;
}

// ═══════════════════════════════════════════════════════════════
section('legacy → blocks');
const fixture = legacyFixture();
const loaded = L.fromLegacy(fixture, { guildId: '1001' });
assert(!!loaded.doc, 'document is produced');
assert(loaded.report.unmapped.length === 0, 'no unmapped fields on a real template',
    JSON.stringify(loaded.report.unmapped));
const doc = loaded.doc;
const byType = t => doc.blocks.filter(b => b.type === t);
assert(byType('text').length === 1, 'content becomes one text block');
assert(byType('text')[0].text === fixture.content, 'content is preserved character for character');
assert(byType('embed').length === 1, 'one embed block');

const embed = byType('embed')[0];
assert(embed.title === 'Roles' && embed.description === 'Choose what you want.', 'embed title + description');
assert(embed.color === '#7c5cbf', 'colour int → hex', embed.color);
assert(embed.author === 'Nero', 'author name');
assert(embed.authorIcon === 'https://cdn.example/author.png', 'author icon URL');
assert(embed.footer === 'Nero', 'footer text');
assert(embed.footerIcon === 'https://cdn.example/footer.png', 'footer icon URL');
assert(embed.image === 'https://cdn.example/big.png', 'image URL');
assert(embed.thumbnail === 'https://cdn.example/thumb.png', 'thumbnail URL');
assert(embed.fields.length === 2 && embed.fields[1].inline === false, 'embed fields + inline flag');

const buttons = byType('role_buttons')[0];
assert(!!buttons, 'buttons become a role_buttons block');
assert(buttons.buttons.length === 2, 'both buttons');
assert(buttons.buttons[0].style === 'success' && buttons.buttons[1].style === 'danger', 'colours map to styles');
assert(buttons.buttons[0].emoji === '🎮', 'button emoji');
assert(buttons.buttons[1].boosterOnly === true, 'boosters-only');
assert(buttons.buttons[1].requiredRoleId === '2001', 'required role');
assert(buttons.buttons[1].expiryDays === 30, 'expiry days');
assert(buttons.panel.exclusive === 1 && buttons.panel.maxRoles === 3 &&
    buttons.panel.requireConfirmation === true, 'panel config');

const select = byType('role_select')[0];
assert(!!select, 'select menu becomes a role_select block');
assert(select.minValues === 1 && select.maxValues === 2, 'min/max values');
assert(select.options[0].roleId === '2004' && select.options[0].description === 'Loud', 'select option fields');

const menu = byType('action_menu')[0];
assert(!!menu, 'action menu becomes an action_menu block');
assert(menu.options[0].actionSetId === 'set_help' && menu.options[0].value === 'opt_help', 'menu option → set + value');
assert(doc.actionSets.length === 1 && doc.actionSets[0].id === 'set_help', 'portable Action Set kept');
assert(doc.actionSets[0].actions[0].allowRoleMentions === false, 'action snake_case → camelCase');
assert(doc.actionSets[0].actions[0].public === true, 'action public flag');

// ═══════════════════════════════════════════════════════════════
section('blocks → legacy (round-trip)');
const back = L.toLegacy(doc);
assert(eq(canonLegacy(back), canonLegacy(fixture)), 'document round-trips field for field',
    JSON.stringify(canonLegacy(back)) + ' !== ' + JSON.stringify(canonLegacy(fixture)));
assert(back.content === fixture.content, 'content untouched by the round-trip');
assert(back.embeds[0].color === 0x7c5cbf, 'colour back to an int');
assert(back.embeds[0].author.icon_url === 'https://cdn.example/author.png', 'author icon survives');
assert(back.embeds[0].footer.icon_url === 'https://cdn.example/footer.png', 'footer icon survives');
assert(back.buttons[1].required_role_id === '2001', 'required role survives');
assert(back.buttons[1].expiry_days === 30, 'expiry survives');
assert(back.select_menus[0].max_values === 2, 'max values survive');
assert(back.panel_config.require_confirmation === true, 'panel survives');
assert(back.action_select_menus[0].options[0].action_set_id === 'set_help', 'menu binding survives');
assert(back.action_sets[0].id === 'set_help' && !('guild_id' in back.action_sets[0]),
    'Action Set is portable (no guild_id)');

// Second trip: doc → legacy → doc → legacy must be stable.
const second = L.toLegacy(L.fromLegacy(back, { guildId: '1001' }).doc);
assert(eq(canonLegacy(second), canonLegacy(back)), 'second round-trip is identical (no drift)');

// ═══════════════════════════════════════════════════════════════
section('nothing is dropped silently');
const lossy = {
    content: 'hi',
    embeds: [],
    buttons: [],
    select_menus: [],
    panel_config: {},
    flags: 32768,
    unknown_thing: { nested: true },
    attachments: [{ name: 'a.png' }],
};
const lossyResult = L.fromLegacy(lossy, { guildId: '1001' });
const where = lossyResult.report.kept.map(u => u.where);
assert(where.indexOf('flags') !== -1, 'unknown top-level key is reported');
assert(where.indexOf('unknown_thing') !== -1, 'unknown nested key is reported');
assert(lossyResult.report.unmapped.some(u => u.where === 'attachments'),
    'attachments are reported, not silently dropped');
assert(lossyResult.doc.blocks.length === 1, 'the rest still imports');
// …and reported means kept, not dropped: the row comes back with them.
const lossyBack = L.toLegacy(lossyResult.doc);
assert(lossyBack.flags === 32768, 'unknown top-level key survives the round trip');
assert(EQ(lossyBack.unknown_thing, { nested: true }), 'unknown nested key survives');
assert(lossyResult.report.diff.length === 0, 'and nothing else moved', JSON.stringify(lossyResult.report.diff));

const trimmed = L.fromLegacy({
    embeds: new Array(12).fill({ title: 'x' }),
    buttons: new Array(30).fill({ label: 'b', role_id: '1' }),
}, {});
assert(trimmed.doc.blocks.filter(b => b.type === 'embed').length === 10, 'embeds capped at 10');
assert(trimmed.doc.blocks.filter(b => b.type === 'role_buttons')[0].buttons.length === 25,
    'buttons capped at 25');
assert(trimmed.report.unmapped.some(u => /^embeds$/.test(u.where)), 'the 2 dropped embeds are reported');
assert(trimmed.report.unmapped.some(u => /^buttons$/.test(u.where)), 'the 5 dropped buttons are reported');

const guildy = L.fromLegacy({
    action_select_menus: [{
        id: 'm', placeholder: 'p', options: [{ value: 'v', label: 'L', action_set_id: 's1' }],
    }],
    action_sets: [{ id: 's1', name: 'S', guild_id: '123', actions: [
        { type: 'send_message', message: 'hi', public: false, allow_role_mentions: false },
    ] }],
}, {});
assert(guildy.report.unmapped.some(u => u.where === 'action_sets[s1].guild_id'),
    'guild_id inside an Action Set is reported and stripped');
assert(!('guild_id' in guildy.doc.actionSets[0]), 'stripped set has no guild_id');

const dangling = L.fromLegacy({
    action_select_menus: [{ id: 'm', options: [{ value: 'v', label: 'L', action_set_id: 'missing' }] }],
}, {});
assert(dangling.report.unmapped.some(u => /not in this document/.test(u.why)),
    'menu pointing at a missing Action Set is reported');

// Legacy single-embed rows (no content/embeds) come back wrapped by the API;
// the bridge must accept either.
const tagged = L.fromLegacy({ title: 'Old row', description: 'legacy', color: 255 }, {});
assert(!!tagged.doc && tagged.doc.blocks.filter(b => b.type === 'embed').length === 1,
    'a bare embed document still imports');

// ═══════════════════════════════════════════════════════════════
section('Discord payload import');
const payload = {
    content: 'Pick a role',
    embeds: [{ title: 'Roles', color: 5814783, footer: { text: 'Nero' } }],
    components: [
        { type: 1, components: [
            { type: 2, style: 1, label: 'Gamer', custom_id: 'rr_2002_draft' },
            { type: 2, style: 5, label: 'Docs', url: 'https://example.com' },
        ] },
        { type: 1, components: [{
            type: 3, placeholder: 'Pick', min_values: 1, max_values: 1,
            options: [{ label: 'Pink', value: '2004' }],
        }] },
    ],
    flags: 0,
};
const imported = L.fromDiscord(payload, { guildId: '1001' });
assert(!!imported.doc, 'Discord payload imports');
assert(imported.doc.blocks.filter(b => b.type === 'text').length === 1, 'content imported');
assert(imported.doc.blocks.filter(b => b.type === 'embed').length === 1, 'embed imported');
const pButtons = imported.doc.blocks.filter(b => b.type === 'role_buttons')[0];
assert(pButtons && pButtons.buttons.length === 2, 'both buttons imported');
assert(pButtons.buttons[0].roleId === '2002', 'role id recovered from custom_id');
assert(pButtons.buttons[0].style === 'primary', 'style 1 → primary');
assert(pButtons.buttons[1].style === 'link' && pButtons.buttons[1].url === 'https://example.com',
    'link button keeps its URL');
const pSelect = imported.doc.blocks.filter(b => b.type === 'role_select')[0];
assert(pSelect && pSelect.options[0].roleId === '2004', 'select option value → role id');
assert(imported.report.unmapped.some(u => u.where === 'flags'), 'flags reported');

const strayButton = L.fromDiscord({
    components: [{ type: 1, components: [{ type: 2, style: 2, label: 'X', custom_id: 'other_1' }] }],
}, {});
assert(strayButton.report.unmapped.some(u => /no role id/.test(u.why)),
    'button without a role id is reported');

// ═══════════════════════════════════════════════════════════════
section('parsing');
assert(L.parse('{"content":"x"}').ok === true, 'valid JSON parses');
assert(L.parse('{oops').ok === false, 'broken JSON reports an error');
assert(/Invalid JSON/.test(L.parse('{oops').error), 'error message is readable');
assert(L.parse('[1,2]').ok === false, 'an array is not a document');

// ═══════════════════════════════════════════════════════════════
console.log('\n' + pass + ' passed, ' + fail + ' failed');
if (fail) {
    console.log('\nFailures:');
    failures.forEach(f => console.log(' - ' + f));
    process.exit(1);
}
