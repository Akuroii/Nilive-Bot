/* ═══════════════════════════════════════════════════════════════
   Prototype fixtures — mock data only.

   • role-buttons  : a realistic role panel showing every button setting
                     (role, style, emoji, required role, boosters-only,
                     expiry) plus the panel modes (exclusive / max roles /
                     confirmation).
   • action-menu   : an Action Select Menu with Action Sets, showing each
                     option and each Action Set's settings.
   • nested-40     : a Components V2 tree that serializes to exactly 40
                     components across 3 containers and a collapsible.
   ═══════════════════════════════════════════════════════════════ */
(function (root) {
    'use strict';

    const D = root.NeroDoc;

    function guildRoles(guildId) {
        return D.guildById(guildId).roles;
    }

    function role(guildId, id) {
        return guildRoles(guildId).find(r => r.id === id) || { id: id, name: 'Role ' + id };
    }

    function roleButtonBlock(guildId) {
        const gamer = role(guildId, guildId === '1002' ? '2102' : '2002');
        const member = role(guildId, guildId === '1002' ? '2101' : '2001');
        const booster = role(guildId, guildId === '1002' ? '2103' : '2005');
        const verified = role(guildId, guildId === '1002' ? '2101' : '2006');
        return D.makeBlock('role_buttons', {
            panel: { exclusive: 1, maxRoles: 2, requireConfirmation: true },
            buttons: [
                D.makeButton({
                    label: 'Gamer', roleId: gamer.id, roleName: gamer.name,
                    style: 'success', emoji: '🎮', expiryDays: 30,
                }),
                D.makeButton({
                    label: 'Events', roleId: role(guildId, '2004').id, roleName: role(guildId, '2004').name,
                    style: 'primary', emoji: '📅', requiredRoleId: member.id,
                    requiredRoleName: member.name,
                }),
                D.makeButton({
                    label: 'Booster perks', roleId: booster.id, roleName: booster.name,
                    style: 'secondary', emoji: '💎', requiredRoleId: verified.id,
                    requiredRoleName: verified.name, boosterOnly: true, expiryDays: 0,
                }),
                D.makeButton({
                    label: 'Announcements', roleId: role(guildId, '2003').id,
                    roleName: role(guildId, '2003').name, style: 'danger', emoji: '📣',
                    requiredRoleId: verified.id, requiredRoleName: verified.name,
                }),
            ],
        });
    }

    function actionMenuBlock(guildId) {
        const rulesSet = D.makeActionSet({
            name: 'Rules handout',
            actions: [{
                type: 'send_message',
                message: '📜 **Server rules**\n1. Be kind.\n2. Keep it on topic.\n3. Ask staff before advertising.',
                public: true,
                allowRoleMentions: false,
            }],
        });
        const ticketSet = D.makeActionSet({
            name: 'Ticket instructions',
            actions: [{
                type: 'send_message',
                message: '🎫 Open a ticket from <#3004> and describe your issue. Staff reply within a day.',
                public: false,
                allowRoleMentions: false,
            }],
        });
        const pingSet = D.makeActionSet({
            name: 'Ping the team',
            actions: [{
                type: 'send_message',
                message: '📣 <@&2003> someone needs a hand in the support thread.',
                public: false,
                allowRoleMentions: true,
            }],
        });
        const menu = D.makeBlock('action_menu', {
            placeholder: 'What do you need?',
            options: [
                D.makeMenuOption({
                    label: 'Server rules', description: 'The short version, in a DM',
                    emoji: '📜', actionSetId: rulesSet.id, value: 'rules',
                }),
                D.makeMenuOption({
                    label: 'Open a ticket', description: 'How to reach staff',
                    emoji: '🎫', actionSetId: ticketSet.id, value: 'ticket',
                }),
                D.makeMenuOption({
                    label: 'Ping the team', description: 'Only if nobody answered',
                    emoji: '📣', actionSetId: pingSet.id, value: 'ping',
                }),
            ],
        });
        return { block: menu, sets: [rulesSet, ticketSet, pingSet] };
    }

    function roleFixture(guildId, format) {
        const doc = D.newDocument(guildId, format);
        doc.blocks = [
            D.makeBlock('text', {
                text: '**Choose your roles**\nPick the roles that fit you. You can change them at any time.',
            }),
            roleButtonBlock(guildId),
        ];
        return doc;
    }

    function actionFixture(guildId, format) {
        const menu = actionMenuBlock(guildId);
        const doc = D.newDocument(guildId, format);
        doc.actionSets = menu.sets;
        doc.blocks = [
            D.makeBlock('text', {
                text: '**Need something?** Pick an option below and I will answer privately.',
            }),
            menu.block,
        ];
        return doc;
    }

    // ── the 40-component V2 fixture ──────────────────────────────
    // Counted against the serialized payload, not the editor tree:
    //   container A: 1 + section 1 + 3 texts + button 1 + separator 1
    //                + section 1 + 2 texts + button 1 + media 1 + separator 1 = 13
    //   container B: 1 + text 1 + section 1 + 3 texts + separator 1
    //                + row 1 + 3 buttons + separator 1                      = 12
    //   container C: 1 + section 1 + 2 texts + button 1 + separator 1
    //                + row 1 + select 1 + separator 1                        = 9
    //   collapsible: 1 + text 1 + section 1 + text 1 + button 1 + text 1    = 6
    //   total = 40
    // Accessories are buttons rather than thumbnails on purpose: a thumbnail
    // with no URL serializes to nothing, which would silently change the
    // fixture's component count.
    function nestedFixture(guildId) {
        const doc = D.newDocument(guildId || '1001', 'v2');
        const gamer = role(guildId, '2002');
        const member = role(guildId, '2001');
        const announcements = role(guildId, '2003');

        function text(value) {
            return D.makeBlock('text', { text: value });
        }

        const containerA = D.makeBlock('container', {
            accentColor: '#5865F2',
            children: [
                D.makeBlock('section', {
                    children: [
                        text('## Welcome to Nero Demo Server'),
                        text('A small place for testing message layouts. Everything here is mock data.'),
                        text('-# Last updated by the staff team'),
                    ],
                    accessory: { kind: 'button', url: '', label: 'About us', style: 'secondary' },
                }),
                D.makeBlock('separator', { divider: true, spacing: 'small' }),
                D.makeBlock('section', {
                    children: [
                        text('**Step 1** — read the rules'),
                        text('Then pick roles in the next message.'),
                    ],
                    accessory: { kind: 'button', url: '', label: 'Read rules', style: 'secondary' },
                }),
                D.makeBlock('media', {
                    items: [
                        { id: D.uid('media_item'), url: 'https://images.example.com/nero-banner.png', description: 'Server banner' },
                    ],
                }),
                D.makeBlock('separator', { divider: false, spacing: 'large' }),
            ],
        });

        const containerB = D.makeBlock('container', {
            accentColor: '#57F287',
            children: [
                text('### Roles'),
                D.makeBlock('section', {
                    children: [
                        text('**Gamer** — ping for game nights.'),
                        text('**Events** — announcements for events.'),
                        text('**Announcements** — rare, important news.'),
                    ],
                    accessory: { kind: 'none', url: '', label: '', style: 'secondary' },
                }),
                D.makeBlock('separator', { divider: true, spacing: 'small' }),
                D.makeBlock('role_buttons', {
                    panel: { exclusive: 0, maxRoles: 0, requireConfirmation: false },
                    buttons: [
                        D.makeButton({
                            label: 'Gamer', roleId: gamer.id, roleName: gamer.name,
                            style: 'success', emoji: '🎮', expiryDays: 30,
                        }),
                        D.makeButton({
                            label: 'Events', roleId: '2004', roleName: 'Events',
                            style: 'primary', emoji: '📅', requiredRoleId: member.id,
                            requiredRoleName: member.name,
                        }),
                        D.makeButton({
                            label: 'Announcements', roleId: announcements.id, roleName: announcements.name,
                            style: 'secondary', emoji: '📣',
                        }),
                    ],
                }),
                D.makeBlock('separator', { divider: true, spacing: 'small' }),
            ],
        });

        const containerC = D.makeBlock('container', {
            accentColor: '#FEE75C',
            children: [
                D.makeBlock('section', {
                    children: [
                        text('**Support**'),
                        text('Open a ticket if nothing below helps.'),
                    ],
                    accessory: { kind: 'button', url: '', label: 'Get help', style: 'secondary' },
                }),
                D.makeBlock('separator', { divider: true, spacing: 'small' }),
                D.makeBlock('role_select', {
                    placeholder: 'Pick a support topic…',
                    options: [
                        D.makeSelectOption({
                            label: 'Account help', roleId: '2001', roleName: 'Member',
                            description: 'Login, verification, name changes', emoji: '🔐',
                        }),
                    ],
                }),
                D.makeBlock('separator', { divider: true, spacing: 'small' }),
            ],
        });

        const collapsible = D.makeBlock('collapsible', {
            label: 'More details',
            open: true,
            children: [
                text('This collapsible groups extra detail so the message stays short.'),
                D.makeBlock('section', {
                    children: [text('Its contents are ordinary components.')],
                    accessory: { kind: 'button', url: '', label: 'Explain', style: 'secondary' },
                }),
                text('-# End of the details block'),
            ],
        });

        doc.blocks = [containerA, containerB, containerC, collapsible];
        return doc;
    }

    function classicSample(guildId) {
        const doc = D.newDocument(guildId, 'classic');
        doc.blocks = [
            D.makeBlock('text', { text: '**Welcome to the server!** Read the rules and say hello.' }),
            D.makeBlock('embed', {
                title: 'Server rules',
                description: '1. Be kind.\n2. Keep it on topic.\n3. No advertising without permission.',
                color: '#7c5cbf',
                author: 'Nero',
                footer: 'Updated today',
                fields: [
                    { id: D.uid('field'), name: 'Staff', value: 'Open a ticket to reach us', inline: true },
                    { id: D.uid('field'), name: 'Chat', value: 'Use #general', inline: true },
                ],
            }),
            D.makeBlock('attachments', { files: [] }),
            roleButtonBlock(guildId),
        ];
        return doc;
    }

    const CATALOG = [
        {
            id: 'roles', label: 'Role buttons + panel', formats: ['classic', 'v2'],
            build: function (guildId, format) { return roleFixture(guildId, format); },
        },
        {
            id: 'menus', label: 'Action Menu + Action Sets', formats: ['classic', 'v2'],
            build: function (guildId, format) { return actionFixture(guildId, format); },
        },
        {
            id: 'nested-40', label: '40-component nested fixture (V2)', formats: ['v2'],
            build: function (guildId) { return nestedFixture(guildId); },
        },
        {
            id: 'classic', label: 'Classic sample (content + embed + panel)', formats: ['classic'],
            build: function (guildId) { return classicSample(guildId); },
        },
    ];

    function load(id, guildId, format) {
        const entry = CATALOG.find(f => f.id === id);
        if (!entry) return null;
        const doc = entry.build(guildId, format);
        doc.format = format === 'v2' ? 'v2' : 'classic';
        return doc;
    }

    root.NeroFixtures = { CATALOG: CATALOG, load: load, nestedFixture: nestedFixture };
})(window);
