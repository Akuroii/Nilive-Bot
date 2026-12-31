/* ═══════════════════════════════════════════════════════════════
   Nero message editor — PROTOTYPE document model (mock, local only).

   Two formats, one document envelope:

     format: 'classic'  → content + embeds + action rows  (current /embed-builder)
     format: 'v2'       → flags=32768 + a component tree  (Components V2)

   The renderer never reads this structure. `toPayload()` produces the
   exact JSON a send route would post; the preview consumes ONLY that
   payload. This is the property the prototype exists to prove.

   NOT production code: no Flask, no fetch, no database. The production
   proposal is to extend `dashboard/static/js/embed/model.js` with the
   same two-format envelope instead of adding a third model (see
   docs/nero-editor-audit/03-document-model.md).
   ═══════════════════════════════════════════════════════════════ */
(function (root) {
    'use strict';

    // Discord component type ids (public API).
    const T = {
        ACTION_ROW: 1,
        BUTTON: 2,
        SELECT: 3,
        SECTION: 9,
        TEXT: 10,
        THUMBNAIL: 11,
        MEDIA: 12,
        SEPARATOR: 14,
        CONTAINER: 17,
        // Discord Component Reference: Collapsible is type 24; type 18 is a modal Label.
        COLLAPSIBLE: 24,
    };

    const IS_COMPONENTS_V2 = 1 << 15; // 32768

    const LIMITS = {
        classic: {
            content: 2000,
            embeds: 10,
            embedTotalChars: 6000,
            embedTitle: 256,
            embedDescription: 4096,
            embedFields: 25,
            fieldName: 256,
            fieldValue: 1024,
            footer: 2048,
            author: 256,
            attachments: 10,
            rows: 5,
            buttons: 25,
            selectOptions: 25,
            buttonLabel: 80,
            placeholder: 150,
            optionLabel: 100,
            optionDescription: 100,
        },
        v2: {
            components: 40,
            textChars: 4000,
            topLevelComponents: 10,
            textDisplay: 4000,
        },
    };

    // ── ids ──────────────────────────────────────────────────────
    let seq = 0;
    function uid(prefix) {
        seq += 1;
        return String(prefix || 'id') + '_' + seq.toString(36) + Math.random().toString(36).slice(2, 5);
    }

    // ── blocks ───────────────────────────────────────────────────
    const BLOCK_TYPES = {
        text: { label: 'Text', short: 'Text', format: 'both' },
        embed: { label: 'Embed', short: 'Embed', format: 'classic' },
        attachments: { label: 'Attachments', short: 'Files', format: 'both' },
        role_buttons: { label: 'Role buttons', short: 'Buttons', format: 'both' },
        role_select: { label: 'Role select', short: 'Select', format: 'both' },
        action_menu: { label: 'Action menu', short: 'Menu', format: 'both' },
        container: { label: 'Container', short: 'Container', format: 'v2' },
        section: { label: 'Section', short: 'Section', format: 'v2' },
        media: { label: 'Media gallery', short: 'Media', format: 'v2' },
        separator: { label: 'Separator', short: 'Divider', format: 'v2' },
        collapsible: { label: 'Collapsible', short: 'Details', format: 'v2' },
    };

    function makeBlock(type, overrides) {
        const base = { id: uid(type), type: type };
        let block;
        switch (type) {
            case 'text':
                block = Object.assign(base, { text: '' });
                break;
            case 'embed':
                block = Object.assign(base, {
                    title: '', titleUrl: '', description: '', color: '#7c5cbf',
                    timestamp: '',
                    author: '', authorIcon: '', authorUrl: '',
                    footer: '', footerIcon: '',
                    image: '', thumbnail: '', fields: [],
                });
                break;
            case 'attachments':
                block = Object.assign(base, { files: [] });
                break;
            case 'role_buttons':
                block = Object.assign(base, {
                    buttons: [],
                    panel: { exclusive: 0, maxRoles: 0, requireConfirmation: false },
                });
                break;
            case 'role_select':
                block = Object.assign(base, {
                    placeholder: 'Select a role…', minValues: 1, maxValues: 1, options: [],
                });
                break;
            case 'action_menu':
                block = Object.assign(base, {
                    placeholder: 'Choose an option…', minValues: 1, maxValues: 1, options: [],
                });
                break;
            case 'container':
                block = Object.assign(base, { accentColor: '#5865F2', spoiler: false, children: [] });
                break;
            case 'section':
                block = Object.assign(base, {
                    children: [{ id: uid('text'), type: 'text', text: '' }],
                    accessory: { kind: 'none', url: '', label: '', style: 'secondary' },
                });
                break;
            case 'media':
                block = Object.assign(base, { items: [{ id: uid('media'), url: '', description: '' }] });
                break;
            case 'separator':
                block = Object.assign(base, { divider: true, spacing: 'small' });
                break;
            case 'collapsible':
                block = Object.assign(base, { label: 'Details', open: true, children: [] });
                break;
            default:
                throw new Error('Unknown block type: ' + type);
        }
        return Object.assign(block, overrides || {});
    }

    function withId(obj, prefix) {
        if (!obj.id) obj.id = uid(prefix);
        return obj;
    }
    function makeField(patch) {
        return withId(Object.assign({ name: '', value: '', inline: false }, patch || {}), 'field');
    }
    // What a button DOES is one explicit choice, stored on the button. The
    // settings for the other choices stay on the object, so switching back
    // and forth never loses the role, the URL or the Action Set.
    function buttonKind(button) {
        if (!button) return 'role';
        if (button.does === 'link' || button.does === 'action') return button.does;
        if (button.does === 'role') return 'role';
        return button.style === 'link' && button.url ? 'link' : 'role';
    }

    function makeButton(patch) {
        return withId(Object.assign({
            label: '', roleId: '', roleName: '', style: 'primary',
            emoji: '', url: '', requiredRoleId: '', requiredRoleName: '',
            boosterOnly: false, expiryDays: 0,
            does: 'role', actionSetId: '', actionSetName: '',
        }, patch || {}), 'btn');
    }
    function makeSelectOption(patch) {
        return withId(Object.assign({
            label: '', roleId: '', roleName: '', description: '', emoji: '',
            boosterOnly: false, requiredRoleId: '', requiredRoleName: '', expiryDays: 0,
        }, patch || {}), 'opt');
    }
    function makeMenuOption(patch) {
        return withId(Object.assign({
            label: '', description: '', emoji: '', actionSetId: '', value: '',
        }, patch || {}), 'opt');
    }
    function makeActionSet(patch) {
        return withId(Object.assign({
            name: '', actions: [{
                type: 'send_message', message: '', public: false, allowRoleMentions: false,
            }],
        }, patch || {}), 'set');
    }

    // The servers, roles and channels the editor knows about. Empty until the
    // page hands over what the session already has (setContext below): the
    // editor never invents a server, a role or a channel.
    const EMPTY_GUILD = { id: '', name: '', roles: [], channels: [] };
    let GUILDS = [EMPTY_GUILD];

    function normalizeRole(role) {
        if (!role || role.id == null) return null;
        return {
            id: String(role.id),
            name: String(role.name || role.text || role.id),
            color: role.color || null,
            position: Number.isFinite(role.position) ? role.position : 0,
            managed: !!role.managed,
            assignable: role.assignable !== false,
        };
    }

    function normalizeChannel(channel) {
        if (!channel || channel.id == null) return null;
        return {
            id: String(channel.id),
            name: String(channel.name || channel.text || channel.id),
            type: channel.type == null ? 'text' : channel.type,
        };
    }

    // Called once at boot with the session's own server (and again if the page
    // ever switches server). Anything missing is simply absent — a picker with
    // no roles says so instead of showing a demo guild.
    function setContext(context) {
        const list = Array.isArray(context) ? context : (context ? [context] : []);
        GUILDS = list.map(entry => ({
            id: String(entry.id || ''),
            name: String(entry.name || ''),
            roles: (entry.roles || []).map(normalizeRole).filter(Boolean),
            channels: (entry.channels || []).map(normalizeChannel).filter(Boolean),
        })).filter(entry => entry.id);
        if (!GUILDS.length) GUILDS = [EMPTY_GUILD];
        return GUILDS;
    }

    function guildById(id) {
        return GUILDS.find(g => g.id === String(id)) || GUILDS[0];
    }

    function newDocument(guildId, format) {
        const guild = guildById(guildId);
        return {
            schema: 1,
            id: uid('doc'),
            guildId: guild.id,
            format: format === 'v2' ? 'v2' : 'classic',
            blocks: [],
            actionSets: [],
            target: { channelId: '', note: '' },
        };
    }

    function cloneDoc(doc) {
        return JSON.parse(JSON.stringify(doc));
    }

    // ── summaries (collapsed rows) ───────────────────────────────
    // A collapsed row shows the first line of what the block says. Line one
    // is what the owner recognises; a joined blob loses it.
    function firstLine(s) {
        const raw = String(s == null ? '' : s).replace(/\r\n?/g, '\n').split('\n');
        for (let i = 0; i < raw.length; i += 1) {
            const line = raw[i].trim();
            if (line) return line;
        }
        return '';
    }

    function clip(s, n) {
        s = firstLine(s)
            .replace(/\*\*|__|##+|-#|`/g, '')
            .replace(/\s+/g, ' ')
            .trim();
        return s.length > n ? s.slice(0, n - 1) + '…' : s;
    }

    function describe(block, doc) {
        switch (block.type) {
            case 'text':
                return clip(block.text, 54) || 'No text yet';
            case 'embed': {
                const bits = [block.title || clip(block.description, 40) || 'Empty embed'];
                if (block.fields.length) bits.push(block.fields.length + ' field' + (block.fields.length === 1 ? '' : 's'));
                return bits.join(' · ');
            }
            case 'attachments':
                if (!block.files.length) return 'No files attached';
                return block.files.map(f => f.name).join(', ');
            case 'role_buttons': {
                // The panel's own settings belong in the collapsed row: the
                // confirmation switch changes what the bot does to a member's
                // roles, and it should not take opening the block to notice.
                const panel = block.panel || {};
                const mode = [];
                if (panel.exclusive) mode.push('exclusive');
                if (panel.maxRoles) mode.push('max ' + panel.maxRoles + (panel.maxRoles === 1 ? ' role' : ' roles'));
                if (panel.requireConfirmation) mode.push('asks for confirmation first');
                const bits = [];
                if (!block.buttons.length) {
                    bits.push('No buttons');
                } else {
                    bits.push(block.buttons.length + ' button' + (block.buttons.length === 1 ? '' : 's'));
                    bits.push(block.buttons.map(b => b.label || b.roleName).slice(0, 3).join(', '));
                }
                return bits.concat(mode).join(' · ');
            }
            case 'role_select': {
                const n = block.options.length;
                return (n ? n + ' option' + (n === 1 ? '' : 's') : 'No options') + ' · ' + block.placeholder;
            }
            case 'action_menu': {
                const n = block.options.length;
                return (n ? n + ' option' + (n === 1 ? '' : 's') : 'No options') + ' · ' + block.placeholder;
            }
            case 'container':
                return (block.children.length ? block.children.length + ' child' + (block.children.length === 1 ? '' : 'ren') : 'Empty container');
            case 'section':
                return clip(block.children.map(c => c.text).join('\n'), 48) || 'Empty section';
            case 'media':
                return block.items.length + ' media item' + (block.items.length === 1 ? '' : 's');
            case 'separator':
                return (block.divider ? 'Divider' : 'Blank space') + ' · ' + block.spacing;
            case 'collapsible':
                return (block.label || 'Details') + ' · ' + (block.open ? 'expanded' : 'collapsed') +
                    ' · ' + block.children.length + ' child block' + (block.children.length === 1 ? '' : 's');
            default:
                return '';
        }
    }

    // ── emoji + colour helpers ───────────────────────────────────
    function emojiObject(raw) {
        const value = String(raw || '').trim();
        if (!value) return null;
        const m = value.match(/^<(a?):(\w+):(\d+)>$/);
        if (m) return { id: m[3], name: m[2], animated: m[1] === 'a' };
        return { name: Array.from(value)[0] || value };
    }

    function colorToInt(value) {
        const raw = String(value || '').trim().replace(/^#/, '');
        if (!/^[0-9a-fA-F]{6}$/.test(raw)) return null;
        return parseInt(raw, 16);
    }

    const STYLE = { primary: 1, secondary: 2, success: 3, danger: 4, link: 5 };

    function buttonWire(btn) {
        const kind = buttonKind(btn);
        const comp = {
            type: T.BUTTON,
            style: STYLE[btn.style] || 1,
            label: String(btn.label || btn.roleName || 'Role').slice(0, 80),
            custom_id: 'rr_' + (btn.roleId || '0') + '_draft',
        };
        if (kind === 'link' && btn.url) {
            comp.style = 5;
            comp.url = String(btn.url);
            delete comp.custom_id;
        } else if (kind === 'action') {
            // An action button runs an Action Set; the send stage gives it a
            // real custom_id. Stored here so the draft is complete.
            comp.custom_id = 'act_btn_draft_' + (btn.actionSetId || '0');
            comp.style = STYLE[btn.style === 'link' ? 'primary' : btn.style] || 1;
        }
        const emoji = emojiObject(btn.emoji);
        if (emoji) comp.emoji = emoji;
        return comp;
    }

    function clampMinMax(value, fallback) {
        const n = parseInt(value, 10);
        if (!isFinite(n)) return fallback;
        return Math.min(25, Math.max(0, n));
    }

    function roleSelectWire(block, rowIndex) {
        return {
            type: T.SELECT,
            custom_id: 'rr_sel_draft_' + rowIndex,
            placeholder: String(block.placeholder || 'Select a role…').slice(0, 150),
            min_values: clampMinMax(block.minValues, 1),
            max_values: clampMinMax(block.maxValues, 1),
            options: block.options.slice(0, 25).map(opt => {
                const item = {
                    label: String(opt.label || opt.roleName || 'Role').slice(0, 100),
                    value: String(opt.roleId || ''),
                };
                if (opt.description) item.description = String(opt.description).slice(0, 100);
                const emoji = emojiObject(opt.emoji);
                if (emoji) item.emoji = emoji;
                return item;
            }),
        };
    }

    function actionMenuWire(block, rowIndex) {
        return {
            type: T.SELECT,
            custom_id: 'act_sel_draft_' + rowIndex,
            placeholder: String(block.placeholder || 'Choose an option…').slice(0, 150),
            min_values: clampMinMax(block.minValues, 1),
            max_values: clampMinMax(block.maxValues, 1),
            options: block.options.slice(0, 25).map(opt => {
                const item = {
                    label: String(opt.label || 'Option').slice(0, 100),
                    value: String(opt.value || opt.label || 'option'),
                };
                if (opt.description) item.description = String(opt.description).slice(0, 100);
                const emoji = emojiObject(opt.emoji);
                if (emoji) item.emoji = emoji;
                return item;
            }),
        };
    }

    // ── payload: classic ─────────────────────────────────────────
    function embedWire(embed) {
        const out = {};
        if (embed.title) out.title = embed.title;
        if (embed.titleUrl) out.url = embed.titleUrl;
        if (embed.timestamp) out.timestamp = embed.timestamp;
        if (embed.description) out.description = embed.description;
        const color = colorToInt(embed.color);
        if (color !== null) out.color = color;
        if (embed.author || embed.authorIcon || embed.authorUrl) {
            out.author = { name: embed.author || '​' };
            if (embed.authorUrl) out.author.url = embed.authorUrl;
            if (embed.authorIcon) out.author.icon_url = embed.authorIcon;
        }
        if (embed.footer || embed.footerIcon) {
            out.footer = { text: embed.footer || '​' };
            if (embed.footerIcon) out.footer.icon_url = embed.footerIcon;
        }
        if (embed.thumbnail) out.thumbnail = { url: embed.thumbnail };
        if (embed.image) out.image = { url: embed.image };
        if (embed.fields.length) {
            out.fields = embed.fields.map(f => ({
                name: f.name || '​', value: f.value || '​', inline: !!f.inline,
            }));
        }
        return out;
    }

    function attachmentsOf(doc) {
        const files = [];
        doc.blocks.forEach(block => {
            if (block.type === 'attachments') files.push.apply(files, block.files);
        });
        return files;
    }

    function classicRows(doc) {
        const rows = [];
        doc.blocks.forEach(block => {
            if (block.type === 'role_buttons' && block.buttons.length) {
                for (let i = 0; i < block.buttons.length && i < 25; i += 5) {
                    rows.push({ type: T.ACTION_ROW, components: block.buttons.slice(i, i + 5).map(buttonWire) });
                }
            } else if (block.type === 'role_select' && block.options.length) {
                rows.push({ type: T.ACTION_ROW, components: [roleSelectWire(block, rows.length)] });
            } else if (block.type === 'action_menu' && block.options.length) {
                rows.push({ type: T.ACTION_ROW, components: [actionMenuWire(block, rows.length)] });
            }
        });
        return rows;
    }

    function toClassicPayload(doc) {
        const payload = {};
        const content = doc.blocks
            .filter(b => b.type === 'text' && String(b.text || '').trim())
            .map(b => b.text)
            .join('\n');
        if (content) payload.content = content;
        const embeds = doc.blocks
            .filter(b => b.type === 'embed')
            .map(embedWire)
            .filter(e => Object.keys(e).length > 0);
        if (embeds.length) payload.embeds = embeds;
        const rows = classicRows(doc);
        if (rows.length) payload.components = rows;
        const files = attachmentsOf(doc);
        if (files.length) payload.attachments = files.map((f, i) => ({ id: String(i), filename: f.name }));
        return payload;
    }

    // ── payload: Components V2 ───────────────────────────────────
    function v2Node(block, context) {
        switch (block.type) {
            case 'text':
                return block.text ? { type: T.TEXT, content: block.text } : null;
            case 'separator':
                return {
                    type: T.SEPARATOR,
                    divider: !!block.divider,
                    spacing: block.spacing === 'large' ? 2 : 1,
                };
            case 'media':
                return block.items.length ? {
                    type: T.MEDIA,
                    items: block.items.filter(i => i.url).map(i => {
                        const item = { media: { url: i.url } };
                        if (i.description) item.description = i.description;
                        return item;
                    }),
                } : null;
            case 'section': {
                const texts = block.children.filter(c => c.type === 'text' && c.text)
                    .slice(0, 3)
                    .map(c => ({ type: T.TEXT, content: c.text }));
                if (!texts.length) return null;
                const node = { type: T.SECTION, components: texts };
                if (block.accessory && block.accessory.kind === 'thumbnail' && block.accessory.url) {
                    node.accessory = { type: T.THUMBNAIL, media: { url: block.accessory.url } };
                } else if (block.accessory && block.accessory.kind === 'button' && block.accessory.label) {
                    node.accessory = {
                        type: T.BUTTON,
                        style: STYLE[block.accessory.style] || 2,
                        label: String(block.accessory.label).slice(0, 80),
                        custom_id: 'section_draft_' + block.id,
                    };
                }
                return node;
            }
            case 'container': {
                const children = block.children.map(c => v2Node(c, 'container')).filter(Boolean);
                if (!children.length) return null;
                const node = { type: T.CONTAINER, components: children };
                const accent = colorToInt(block.accentColor);
                if (accent !== null) node.accent_color = accent;
                if (block.spoiler) node.spoiler = true;
                return node;
            }
            case 'collapsible': {
                const children = block.children.map(c => v2Node(c, 'collapsible')).filter(Boolean);
                if (!children.length) return null;
                return {
                    type: T.COLLAPSIBLE,
                    items: [{
                        label: String(block.label || 'Details').slice(0, 100),
                        expanded: !!block.open,
                        components: children,
                    }],
                };
            }
            case 'role_buttons': {
                if (!block.buttons.length) return null;
                const row = { type: T.ACTION_ROW, components: block.buttons.slice(0, 5).map(buttonWire) };
                return row;
            }
            case 'role_select':
                return block.options.length
                    ? { type: T.ACTION_ROW, components: [roleSelectWire(block, 0)] }
                    : null;
            case 'action_menu':
                return block.options.length
                    ? { type: T.ACTION_ROW, components: [actionMenuWire(block, 0)] }
                    : null;
            case 'embed':
                // A V2 message cannot carry embeds; the conversion builds
                // containers instead. See classicToV2().
                return null;
            default:
                return null;
        }
    }

    function toV2Payload(doc) {
        const components = doc.blocks.map(b => v2Node(b, 'root')).filter(Boolean);
        // V2 text-display mentions do not ping unless an owner opts in later.
        const payload = { flags: IS_COMPONENTS_V2, allowed_mentions: { parse: [] } };
        if (components.length) payload.components = components;
        const files = attachmentsOf(doc);
        if (files.length) payload.attachments = files.map((f, i) => ({ id: String(i), filename: f.name }));
        return payload;
    }

    function toPayload(doc) {
        return doc.format === 'v2' ? toV2Payload(doc) : toClassicPayload(doc);
    }

    // ── budgets, derived from the payload (what is actually sent) ─
    function walk(node, visit) {
        if (!node || typeof node !== 'object') return;
        visit(node);
        (node.components || []).forEach(child => walk(child, visit));
        // Collapsible item objects are not components; their child components are.
        (node.items || []).forEach(item => (item.components || []).forEach(child => walk(child, visit)));
        if (node.accessory) walk(node.accessory, visit);
    }

    function v2Budget(payload) {
        let components = 0;
        let textChars = 0;
        (payload.components || []).forEach(node => {
            walk(node, n => {
                components += 1;
                if (n.type === T.TEXT) textChars += String(n.content || '').length;
            });
        });
        return {
            components: components,
            textChars: textChars,
            topLevel: (payload.components || []).length,
        };
    }

    function classicBudget(doc, payload) {
        const embeds = payload.embeds || [];
        let embedChars = 0;
        embeds.forEach(e => {
            embedChars += String(e.title || '').length + String(e.description || '').length;
            (e.fields || []).forEach(f => {
                embedChars += String(f.name || '').length + String(f.value || '').length;
            });
            embedChars += String((e.author && e.author.name) || '').length;
            embedChars += String((e.footer && e.footer.text) || '').length;
        });
        return {
            content: String(payload.content || '').length,
            embeds: embeds.length,
            embedChars: embedChars,
            rows: (payload.components || []).length,
            attachments: (payload.attachments || []).length,
        };
    }

    // ── validation ───────────────────────────────────────────────
    function validate(doc) {
        const issues = [];
        const add = (severity, message, blockId) => issues.push({ severity, message, blockId: blockId || null });
        const L = LIMITS.classic;
        const payload = toPayload(doc);

        const evilRe = /[\u0000-\u0008\u000b\u000c\u000e-\u001f]/;

        function checkText(text, max, label, blockId) {
            if (text.length > max) add('error', label + ' is ' + text.length + ' characters; Discord allows ' + max + '.', blockId);
            if (evilRe.test(text)) add('error', label + ' contains control characters Discord rejects.', blockId);
        }

        doc.blocks.forEach(block => {
            switch (block.type) {
                case 'text':
                    checkText(String(block.text || ''), doc.format === 'v2' ? LIMITS.v2.textDisplay : L.content, 'Text', block.id);
                    break;
                case 'embed': {
                    checkText(block.title || '', L.embedTitle, 'Embed title', block.id);
                    checkText(block.description || '', L.embedDescription, 'Embed description', block.id);
                    if (block.fields.length > L.embedFields) add('error', 'An embed carries at most 25 fields.', block.id);
                    block.fields.forEach(f => {
                        checkText(f.name || '', L.fieldName, 'Field name', block.id);
                        checkText(f.value || '', L.fieldValue, 'Field value', block.id);
                    });
                    if (block.footerIcon && !String(block.footer).trim()) add('error', 'Footer text is required when a footer icon is set.', block.id);
                    break;
                }
                case 'role_buttons':
                    if (block.buttons.length > L.buttons) add('error', 'A message carries at most 25 buttons (5 rows).', block.id);
                    block.buttons.forEach((b, i) => {
                        const kind = buttonKind(b);
                        if (kind === 'role' && !b.roleId) add('error', 'Button ' + (i + 1) + ' needs a role.', block.id);
                        if (kind === 'link' && !String(b.url || '').trim()) {
                            add('error', 'Button ' + (i + 1) + ' is a link and needs a URL.', block.id);
                        }
                        if (kind === 'action') {
                            add('warn', 'Button ' + (i + 1) + ' runs an Action Set. Action buttons are saved here but cannot be sent until the send stage.', block.id);
                        }
                        checkText(b.label || '', L.buttonLabel, 'Button label', block.id);
                        if (kind !== 'link' && b.expiryDays && (!Number.isInteger(b.expiryDays) || b.expiryDays < 0 || b.expiryDays > 365)) {
                            add('error', 'Expiry must be between 0 and 365 days.', block.id);
                        }
                    });
                    if (block.buttons.length > 20) add('warn', 'Buttons fill more than 4 action rows; leave room for selects.', block.id);
                    if (block.panel.maxRoles && block.panel.maxRoles > block.buttons.length) {
                        add('warn', 'Max roles is higher than the number of buttons; it will not bite.', block.id);
                    }
                    break;
                case 'role_select':
                    if (!block.options.length) add('error', 'A role select needs at least one option.', block.id);
                    if (block.options.length > L.selectOptions) add('error', 'A select carries at most 25 options.', block.id);
                    block.options.forEach((o, i) => {
                        if (!o.roleId) add('error', 'Option ' + (i + 1) + ' needs a role.', block.id);
                        checkText(o.label || '', L.optionLabel, 'Option label', block.id);
                        checkText(o.description || '', L.optionDescription, 'Option description', block.id);
                    });
                    checkText(block.placeholder || '', L.placeholder, 'Placeholder', block.id);
                    break;
                case 'action_menu':
                    if (!block.options.length) add('error', 'An action menu needs at least one option.', block.id);
                    block.options.forEach((o, i) => {
                        if (!o.actionSetId) add('error', 'Option ' + (i + 1) + ' needs an Action Set.', block.id);
                        checkText(o.label || '', L.optionLabel, 'Option label', block.id);
                    });
                    checkText(block.placeholder || '', L.placeholder, 'Placeholder', block.id);
                    break;
                case 'section':
                    if (!block.children.some(c => c.text)) add('error', 'A section needs at least one non-empty text.', block.id);
                    if (block.children.filter(c => c.type === 'text').length > 3) add('error', 'A section holds at most 3 text components.', block.id);
                    block.children.forEach(c => {
                        if (c.type !== 'text') add('error', 'A section can only contain text.', block.id);
                    });
                    break;
                case 'media':
                    if (!block.items.some(i => i.url)) add('error', 'A media gallery needs at least one item.', block.id);
                    break;
                case 'container':
                    if (!block.children.length) add('warn', 'This container is empty and will not be sent.', block.id);
                    break;
                case 'collapsible':
                    if (!block.children.length) add('warn', 'This collapsible is empty and will not be sent.', block.id);
                    break;
            }
        });

        // nesting legality (V2)
        if (doc.format === 'v2') {
            function checkChildren(children, context, parentId) {
                children.forEach(child => {
                    if (child.type === 'container' && context !== 'root') {
                        add('error', 'A Container cannot be nested inside another component.', child.id);
                    }
                    if (child.type === 'action_row_row') {
                        add('error', 'Action rows cannot be nested.', child.id);
                    }
                    if (child.type === 'collapsible' && context !== 'root' && context !== 'container') {
                        add('error', 'A collapsible may only sit at the top level or in a container.', child.id);
                    }
                    if (context === 'collapsible' &&
                        !['text', 'section', 'media', 'separator', 'role_buttons', 'role_select', 'action_menu'].includes(child.type)) {
                        add('error', 'A collapsible can only contain Action Rows, Sections, Text Displays, Media Galleries, or Separators.', child.id);
                    }
                    checkChildren(child.children || [], child.type, child.id);
                });
            }
            checkChildren(doc.blocks, 'root', null);

            const budget = v2Budget(payload);
            if (budget.components > LIMITS.v2.components) {
                add('error', budget.components + ' components; Discord allows 40 in a message.');
            }
            if (budget.textChars > LIMITS.v2.textChars) {
                add('error', budget.textChars + ' characters of component text; Discord allows 4000.');
            }
            if (budget.topLevel > LIMITS.v2.topLevelComponents) {
                add('error', budget.topLevel + ' top-level components; Discord allows 10.');
            }
            const embedBlocks = doc.blocks.filter(b => b.type === 'embed');
            if (embedBlocks.length) add('error', 'Embed blocks cannot exist in Components V2. Use Copy Classic to V2.');
            const files = attachmentsOf(doc);
            if (files.length > L.attachments) add('error', 'A message carries at most 10 attachments.');
        } else {
            const budget = classicBudget(doc, payload);
            if (budget.content > L.content) add('error', 'Message content is ' + budget.content + ' characters; Discord allows 2000.');
            if (budget.embeds > L.embeds) add('error', 'A message carries at most 10 embeds.');
            if (budget.embedChars > L.embedTotalChars) {
                add('error', 'Embeds total ' + budget.embedChars + ' characters; Discord allows 6000 per message.');
            }
            if (budget.rows > L.rows) {
                add('error', budget.rows + ' action rows; Discord allows 5 per message (buttons count 5 per row).');
            }
            if (budget.attachments > L.attachments) add('error', 'A message carries at most 10 attachments.');
            const texts = doc.blocks.filter(b => b.type === 'text' && String(b.text || '').trim());
            if (texts.length > 1) add('warn', 'Classic messages have one content field; these text blocks are joined with new lines.');
        }

        if (!Object.keys(payload).length || (!payload.content && !payload.embeds && !payload.components && !payload.attachments)) {
            add('warn', 'Nothing to send yet — add content, an embed, a component or an attachment.');
        }

        // Attachments referenced but no bytes stored yet (runtime state).
        attachmentsOf(doc).forEach(f => {
            if (!f.size) add('warn', 'Attachment "' + f.name + '" has no bytes.');
        });

        return issues;
    }

    // ── Classic → V2 conversion (never in place) ─────────────────
    function classicToV2(source) {
        const doc = newDocument(source.guildId, 'v2');
        doc.id = uid('doc');
        doc.actionSets = cloneDoc(source.actionSets);
        doc.target = cloneDoc(source.target);
        doc.blocks = [];
        const losses = [];
        const changes = [];
        let textBudget = LIMITS.v2.textChars;

        function pushText(text, target, blockId) {
            if (!text) return;
            const room = Math.max(0, textBudget);
            const value = text.length > room ? text.slice(0, room) : text;
            if (value.length < text.length) {
                losses.push('Text was trimmed by ' + (text.length - value.length) + ' characters to fit the 4000-character V2 text budget.');
            }
            textBudget -= value.length;
            target.push({ id: uid('text'), type: 'text', text: value });
        }

        if (source.blocks.some(b => b.type === 'text' && String(b.text || '').trim())) {
            changes.push('Message content becomes Text Display components (V2 has no separate content field).');
        }
        if (source.blocks.some(b => b.type === 'embed')) {
            changes.push('Each embed becomes a Container; its colour becomes the container accent.');
        }
        if (source.blocks.some(b => ['role_buttons', 'role_select', 'action_menu'].includes(b.type))) {
            changes.push('Role buttons, role selects and action menus stay as Action Rows.');
        }
        if (source.blocks.some(b => b.type === 'attachments')) {
            changes.push('Attachments stay attached to the message (V2 keeps them).');
        }

        source.blocks.forEach(block => {
            switch (block.type) {
                case 'text': {
                    const target = doc.blocks;
                    pushText(block.text, target, block.id);
                    break;
                }
                case 'embed': {
                    const children = [];
                    const inner = [];
                    if (block.author) {
                        pushText('**' + block.author + '**', inner);
                        if (block.authorIcon) losses.push('Author icon was dropped (V2 has no author icon).');
                    }
                    if (block.title) pushText('## ' + block.title, inner);
                    if (block.description) pushText(block.description, inner);
                    if (block.fields.length) {
                        const lines = block.fields.map(f => '**' + (f.name || '—') + '** ' + (f.value || ''));
                        pushText(lines.join('\n'), inner);
                        if (block.fields.some(f => f.inline)) {
                            losses.push('Inline field layout was flattened to one column (V2 text has no column layout).');
                        }
                    }
                    if (block.footer) {
                        pushText('-# ' + block.footer, inner);
                        if (block.footerIcon) losses.push('Footer icon was dropped (V2 has no footer icon).');
                    }
                    const container = {
                        id: uid('container'), type: 'container',
                        accentColor: block.color || '#5865F2', spoiler: false, children: [],
                    };
                    if (inner.length) {
                        container.children.push({
                            id: uid('section'), type: 'section', children: inner,
                            accessory: {
                                kind: block.thumbnail ? 'thumbnail' : 'none',
                                url: block.thumbnail || '', label: '', style: 'secondary',
                            },
                        });
                    }
                    if (block.image) {
                        container.children.push({
                            id: uid('media'), type: 'media',
                            items: [{ id: uid('media_item'), url: block.image, description: '' }],
                        });
                    }
                    if (!container.children.length) losses.push('An empty embed was dropped.');
                    else doc.blocks.push(container);
                    break;
                }
                case 'attachments':
                    doc.blocks.push(cloneDoc(block));
                    break;
                case 'role_buttons':
                    doc.blocks.push(cloneDoc(block));
                    break;
                case 'role_select':
                    doc.blocks.push(cloneDoc(block));
                    break;
                case 'action_menu':
                    doc.blocks.push(cloneDoc(block));
                    break;
                default:
                    break;
            }
        });

        const v2 = toV2Payload(doc);
        const budget = v2Budget(v2);
        if (budget.components > LIMITS.v2.components) {
            losses.push('Result has ' + budget.components + ' components; trim to 40 before sending.');
        }
        return { doc: doc, changes: changes, losses: losses, budget: budget };
    }

    root.NeroDoc = {
        T: T,
        IS_COMPONENTS_V2: IS_COMPONENTS_V2,
        LIMITS: LIMITS,
        BLOCK_TYPES: BLOCK_TYPES,
        GUILDS: () => GUILDS,
        setContext: setContext,
        guildById: guildById,
        newDocument: newDocument,
        cloneDoc: cloneDoc,
        uid: uid,
        makeBlock: makeBlock,
        makeField: makeField,
        makeButton: makeButton,
        buttonKind: buttonKind,
        makeSelectOption: makeSelectOption,
        makeMenuOption: makeMenuOption,
        makeActionSet: makeActionSet,
        describe: describe,
        toPayload: toPayload,
        validate: validate,
        v2Budget: v2Budget,
        classicBudget: classicBudget,
        classicToV2: classicToV2,
        attachmentsOf: attachmentsOf,
    };
})(window);
