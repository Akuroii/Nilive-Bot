/* ═══════════════════════════════════════════════════════════════
   Starter messages — "New from starter".

   Three examples a user can start a draft from, plus one that is
   deliberately not offered: the 40-component V2 tree, kept for
   developers and for the tests that check the component budget.

   A starter is a DOCUMENT, not a template row: opening one creates a
   new draft of its own, so nothing already saved on the server or in
   this browser is replaced. Every starter is built from blocks the
   editor can fully edit, so none of them loads as `blocked`.

   Role buttons point at roles the editor already knows about (the same
   list the role picker shows). When roles come from Discord instead of
   the mock guild list, this file needs no change — it asks NeroDoc.
   ═══════════════════════════════════════════════════════════════ */
(function (root) {
    'use strict';

    const D = root.NeroDoc;

    // The first roles of this server, minus anything that looks like
    // @everyone or a Discord-managed premium role.
    function pickableRoles(guildId, count) {
        const roles = (D.guildById(guildId).roles || []).filter(role =>
            role && role.id && role.name && role.name !== '@everyone' && !role.managed);
        return roles.slice(0, count);
    }

    function rolePanel(guildId) {
        const roles = pickableRoles(guildId, 3);
        const buttons = roles.map((role, index) => D.makeButton({
            label: role.name,
            roleId: role.id,
            roleName: role.name,
            style: ['primary', 'secondary', 'success'][index % 3],
        }));
        const block = D.makeBlock('role_buttons', {
            buttons: buttons,
            panel: { exclusive: 0, maxRoles: 2, requireConfirmation: true },
        });
        return [
            D.makeBlock('text', {
                text: '**Pick your roles**\nChoose the ones you want, then tap the button. ' +
                    'You can come back and change this whenever you like.',
            }),
            block,
        ];
    }

    function actionsMenu(guildId) {
        const rulesId = 'as_starter_rules';
        const staffId = 'as_starter_staff';
        const block = D.makeBlock('action_menu', {
            placeholder: 'Choose what you need…',
            minValues: 1,
            maxValues: 1,
            options: [
                D.makeMenuOption({
                    label: 'Show the rules',
                    description: 'Posts the short version of the rules',
                    actionSetId: rulesId,
                }),
                D.makeMenuOption({
                    label: 'Call the staff',
                    description: 'Says a moderator is on the way',
                    actionSetId: staffId,
                }),
            ],
        });
        const sets = [
            D.makeActionSet({
                id: rulesId,
                name: 'Starter · show the rules',
                actions: [{
                    type: 'send_message',
                    message: '**Server rules**\n1. Be kind.\n2. Keep it on topic.\n' +
                        '3. No advertising without permission.',
                    public: true,
                    allowRoleMentions: false,
                }],
            }),
            D.makeActionSet({
                id: staffId,
                name: 'Starter · call the staff',
                actions: [{
                    type: 'send_message',
                    message: 'A moderator has been called and will be with you shortly.',
                    public: true,
                    allowRoleMentions: false,
                }],
            }),
        ];
        return { blocks: [D.makeBlock('text', { text: '**Quick actions**' }), block], sets: sets };
    }

    function announcement(guildId) {
        return [
            D.makeBlock('text', { text: '**Server update**' }),
            D.makeBlock('embed', {
                title: 'What changed this week',
                description: 'A short summary of what is new, and what is coming next.\n' +
                    'Replace this text with your own announcement.',
                color: '#7c5cbf',
                author: 'The staff team',
                footer: 'Thanks for being here',
                fields: [
                    D.makeField({ name: 'New', value: 'Describe what arrived', inline: true }),
                    D.makeField({ name: 'Next', value: 'Describe what is coming', inline: true }),
                ],
            }),
            // An empty files block on purpose: the point of the example is
            // that the message can carry files, and the block says how.
            D.makeBlock('attachments', { files: [] }),
        ];
    }

    const CATALOG = [
        {
            id: 'role-panel',
            label: 'Role panel',
            note: 'A short intro and buttons that hand out roles. Asks the member to confirm first.',
            formats: ['classic', 'v2'],
            build: (guildId) => rolePanel(guildId),
        },
        {
            id: 'actions-menu',
            label: 'Actions menu',
            note: 'A select menu whose options run two portable Action Sets, carried inside the document.',
            formats: ['classic', 'v2'],
            build: (guildId) => actionsMenu(guildId),
        },
        {
            id: 'announcement-files',
            label: 'Announcement with files',
            note: 'An embed announcement plus a files block — add your banner with Choose files.',
            formats: ['classic'],
            build: (guildId) => announcement(guildId),
        },
    ];

    // Not offered anywhere in the UI: a 40-component V2 tree is stress data,
    // not something a server owner should paste into a live channel.
    const DEVELOPER = [
        { id: 'stress-40', label: '40 nested components (V2)', formats: ['v2'] },
    ];

    function entryFor(id) {
        return CATALOG.find(item => item.id === id) ||
            DEVELOPER.find(item => item.id === id) || null;
    }

    function list(format) {
        return CATALOG.filter(item => item.formats.indexOf(format) !== -1);
    }

    // Build a fresh document for a starter id, or null.
    function build(id, guildId, format) {
        const entry = entryFor(id);
        if (!entry) return null;
        let blocks = [];
        let sets = [];
        if (id === 'stress-40') {
            const doc = root.NeroFixtures ? root.NeroFixtures.nestedFixture(guildId) : null;
            if (!doc) return null;
            doc.format = 'v2';
            return doc;
        }
        const built = entry.build(guildId);
        if (Array.isArray(built)) {
            blocks = built;
        } else {
            blocks = built.blocks || [];
            sets = built.sets || [];
        }
        const doc = D.newDocument(guildId, format);
        doc.blocks = blocks;
        doc.actionSets = sets;
        return doc;
    }

    root.NeroStarters = {
        list: list,
        build: build,
        entry: entryFor,
        developerList: () => DEVELOPER.slice(),
    };
})(window);
