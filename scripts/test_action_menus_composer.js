// Unit test suite for Action Select Menus & Action Sets in EmbedComposer
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const composerPath = path.resolve(__dirname, '../dashboard/static/js/embed-composer.js');
const composerCode = fs.readFileSync(composerPath, 'utf8');

const sandbox = {
    window: {},
    document: {
        createElement: () => ({ style: {}, setAttribute: () => {} }),
        head: { appendChild: () => {} },
    },
    URL: {
        createObjectURL: () => 'blob:mock',
        revokeObjectURL: () => {},
    },
    Blob: function(parts) { this.parts = parts; },
    FileReader: function() { this.readAsDataURL = () => {}; },
    console: console,
};

vm.createContext(sandbox);
vm.runInContext(composerCode, sandbox);
const EC = sandbox.EmbedComposer || sandbox.window.EmbedComposer;

let passed = 0;
function test(name, fn) {
    fn();
    passed++;
    console.log(`  PASS: ${name}`);
}

console.log('Running Action Select Menus Composer Tests...');

test('1. Export Studio JSON includes referenced portable action_sets (without guild_id) and round-trips cleanly', () => {
    const state = {
        content: 'Welcome to the server!',
        embeds: [{ title: 'Help Hub', description: 'Pick an option below', color: '#5865f2', fields: [] }],
    };
    const buttons = [];
    const roleSelects = [
        { placeholder: 'Pick a role', options: [{ label: 'Member', role_id: '90001', emoji: '⭐' }] },
    ];
    const actionSelects = [
        {
            placeholder: 'Quick Actions...',
            options: [
                { label: 'Server Rules', value: 'rules', description: 'Read the rules', emoji: '📜', action_set_id: 'as_rules' },
                { label: 'Need Help', value: 'help', description: 'Support steps', emoji: '<a:sparkle:123456789012345678>', action_set_id: 'as_help' },
            ],
        },
    ];
    const allActionSets = [
        {
            id: 'as_rules',
            guild_id: 123456789, // must be stripped on export
            name: 'Show Rules',
            actions: [{ type: 'send_message', message: 'Rule 1: Be nice.', public: false, allow_role_mentions: false }],
        },
        {
            id: 'as_help',
            guild_id: 123456789,
            name: 'Support Info',
            actions: [
                { type: 'send_message', message: 'Open a ticket!', public: true, allow_role_mentions: false },
                { type: 'send_message', message: 'Ping <@&999> if urgent.', public: true, allow_role_mentions: true },
            ],
        },
        {
            id: 'as_unused',
            guild_id: 123456789,
            name: 'Unused Set',
            actions: [{ type: 'send_message', message: 'Should not be exported', public: false, allow_role_mentions: false }],
        },
    ];

    const exported = EC.exportStudioJson(state, buttons, roleSelects, { exclusive: 0, max_roles: 0, require_confirmation: false }, actionSelects, allActionSets);
    assert.strictEqual(exported.action_select_menus.length, 1);
    assert.strictEqual(exported.action_select_menus[0].options.length, 2);
    // Only referenced sets exported
    assert.strictEqual(exported.action_sets.length, 2);
    for (const s of exported.action_sets) {
        assert.strictEqual('guild_id' in s, false, 'Portable action_set must not leak guild_id');
    }

    // Round-trip back through parseMessageJson
    const parsed = EC.parseMessageJson(JSON.stringify(exported));
    assert.strictEqual(parsed.valid, true, `Parse failed: ${JSON.stringify(parsed.errors)}`);
    assert.strictEqual(parsed.state.select_menus.length, 1);
    assert.strictEqual(parsed.state.action_select_menus.length, 1);
    assert.strictEqual(parsed.state.action_select_menus[0].placeholder, 'Quick Actions...');
    assert.strictEqual(parsed.state.action_select_menus[0].options[1].action_set_id, 'as_help');
    assert.strictEqual(parsed.state.action_sets.length, 2);
    assert.strictEqual(parsed.summary.actionSelectCount, 1);
    assert.strictEqual(parsed.summary.selectCount, 1);
});

test('2. Export Discord JSON builds valid Type 3 Action Rows with act_sel_draft_* and no Components V2', () => {
    const state = { content: 'Pick an action', embeds: [] };
    const actionSelects = [
        {
            placeholder: 'Action Menu',
            options: [
                { label: 'Unicode Opt', value: 'u1', emoji: '🔥', action_set_id: 'as_1' },
                { label: 'Custom Opt', value: 'c1', emoji: '<a:wave:987654321098765432>', action_set_id: 'as_1' },
            ],
        },
    ];
    const discordPayload = EC.exportDiscordJson(state, [], [], {}, actionSelects);
    assert.strictEqual('flags' in discordPayload, false, 'Must never set Components V2 flags');
    assert.strictEqual(discordPayload.components.length, 1);
    const row = discordPayload.components[0];
    assert.strictEqual(row.type, 1);
    const sel = row.components[0];
    assert.strictEqual(sel.type, 3);
    assert.ok(sel.custom_id.startsWith('act_sel_draft_'), `Unexpected custom_id: ${sel.custom_id}`);
    assert.deepStrictEqual(JSON.parse(JSON.stringify(sel.options[0].emoji)), { name: '🔥' });
    assert.deepStrictEqual(JSON.parse(JSON.stringify(sel.options[1].emoji)), { id: '987654321098765432', name: 'wave', animated: true });
});

test('3. Import Discord Type 3 act_sel_* components routes to action_select_menus (not role select_menus)', () => {
    const rawDiscord = {
        content: 'Mixed Discord payload',
        components: [
            {
                type: 1,
                components: [{
                    type: 3,
                    custom_id: 'rr_sel_12345_0',
                    placeholder: 'Role picker',
                    options: [{ label: 'Red', value: '90001' }],
                }],
            },
            {
                type: 1,
                components: [{
                    type: 3,
                    custom_id: 'act_sel_12345_1',
                    placeholder: 'Action picker',
                    options: [
                        { label: 'Say Hi', value: 'say_hi', emoji: { name: '👋' } },
                        { label: 'Custom', value: 'cust', emoji: { id: '111222333444555666', name: 'star', animated: true } },
                    ],
                }],
            },
        ],
    };

    const parsed = EC.parseMessageJson(JSON.stringify(rawDiscord));
    assert.strictEqual(parsed.valid, true);
    assert.strictEqual(parsed.state.select_menus.length, 1);
    assert.strictEqual(parsed.state.select_menus[0].placeholder, 'Role picker');
    assert.strictEqual(parsed.state.action_select_menus.length, 1);
    assert.strictEqual(parsed.state.action_select_menus[0].placeholder, 'Action picker');
    assert.strictEqual(parsed.state.action_select_menus[0].options[0].emoji, '👋');
    assert.strictEqual(parsed.state.action_select_menus[0].options[1].emoji, '<a:star:111222333444555666>');
});

test('4. parseMessageJson strips guild_id and rejects non-send_message action types in imported action_sets', () => {
    const payload = {
        content: 'Untrusted import',
        action_select_menus: [
            { placeholder: 'Menu', options: [{ label: 'Run', value: 'run', action_set_id: 'as_good' }] },
        ],
        action_sets: [
            {
                id: 'as_good',
                guild_id: 999999,
                name: 'Safe Set',
                actions: [
                    { type: 'send_message', message: 'Allowed message', public: false, allow_role_mentions: false },
                    { type: 'dangerous_exec', message: 'blocked' },
                ],
            },
            {
                id: 'as_bad',
                name: 'Only Bad Actions',
                actions: [{ type: 'add_role', role_id: '123' }],
            },
        ],
    };
    const parsed = EC.parseMessageJson(JSON.stringify(payload));
    assert.strictEqual(parsed.valid, true);
    assert.strictEqual(parsed.state.action_sets.length, 1);
    assert.strictEqual(parsed.state.action_sets[0].id, 'as_good');
    assert.strictEqual('guild_id' in parsed.state.action_sets[0], false);
    assert.strictEqual(parsed.state.action_sets[0].actions.length, 1);
});

test('5. Combined 5-Action-Row limit triggers warning on import when exceeded', () => {
    const payload = {
        content: 'Too many rows',
        buttons: [{ label: 'B1', role_id: '1' }], // 1 row
        select_menus: [
            { placeholder: 'R1', options: [{ label: 'O', role_id: '1' }] },
            { placeholder: 'R2', options: [{ label: 'O', role_id: '2' }] },
        ], // 2 rows
        action_select_menus: [
            { placeholder: 'A1', options: [{ label: 'O', value: 'o1', action_set_id: 's1' }] },
            { placeholder: 'A2', options: [{ label: 'O', value: 'o2', action_set_id: 's1' }] },
            { placeholder: 'A3', options: [{ label: 'O', value: 'o3', action_set_id: 's1' }] },
        ], // 3 rows -> total 6 rows!
    };
    const parsed = EC.parseMessageJson(JSON.stringify(payload));
    assert.strictEqual(parsed.valid, true);
    assert.ok(
        parsed.warnings.some(w => w && w.code === 'ACTION_ROW_LIMIT_EXCEEDED'),
        `Expected ACTION_ROW_LIMIT_EXCEEDED warning, got: ${JSON.stringify(parsed.warnings)}`
    );
});

test('6. Preview renders Action Select Menus distinctly from Role Select Menus and escapes HTML', () => {
    let rendered = '';
    const mockContainer = {
        set innerHTML(val) { rendered = val; },
        get innerHTML() { return rendered; },
    };
    EC.renderPreview(mockContainer, {
        content: 'Preview test',
        embeds: [],
        components: [
            { type: 3, kind: 'role', placeholder: 'Pick Role', options: [{ label: 'Mod', role_id: '1' }] },
            {
                type: 3,
                kind: 'action',
                placeholder: 'Action <script>alert(1)</script>',
                options: [{ label: '<b>Info</b>', value: 'info', emoji: '⚡', action_set_id: 'as_1' }],
            },
        ],
    });
    assert.ok(rendered.includes('eb-comp-select-action'), 'Missing Action Select preview class');
    assert.ok(rendered.includes('eb-comp-select-kind-action'), 'Missing Action Select badge class');
    assert.ok(rendered.includes('Action Menu'), 'Missing Action Menu badge text');
    assert.ok(!rendered.includes('<script>alert(1)</script>'), 'Unescaped HTML in placeholder');
    assert.ok(!rendered.includes('<b>Info</b>'), 'Unescaped HTML in option label');
});

test('7. Backward compatibility: exportStudioJson & exportDiscordJson work with 4 args', () => {
    const state = { content: 'Legacy call', embeds: [] };
    const s = EC.exportStudioJson(state, [], [], { exclusive: 0, max_roles: 0, require_confirmation: false });
    assert.strictEqual('action_select_menus' in s, false);
    const d = EC.exportDiscordJson(state, [], [], {});
    assert.strictEqual(d.content, 'Legacy call');
});

console.log(`All ${passed} Action Select Menus Composer tests PASSED.`);
