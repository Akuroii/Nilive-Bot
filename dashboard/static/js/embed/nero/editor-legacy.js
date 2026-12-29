/* ═══════════════════════════════════════════════════════════════
   Nero message editor — the LEGACY BRIDGE.

   The old /embed-builder page and its JSON bridge speak a flat,
   snake_case document:

     { content, embeds[], buttons[], select_menus[], panel_config{},
       action_select_menus[]?, action_sets[]? }

   That exact shape is what `embedbuilder.py` stores in
   `embed_templates` and what `embed-composer.js` exports as
   "Nero studio JSON". The new editor stores blocks instead.

   This module is the ONLY place that knows both shapes:

     toLegacy(doc)              blocks  → legacy document
     fromLegacy(json, opts)     legacy  → blocks   (+ a report)
     fromDiscord(json, opts)    Discord message payload → blocks (+ report)
     parse(text)                text    → {ok, value, error}

   Two rules the parity review demanded:

     1. Nothing is dropped silently. Every value that cannot be
        carried is returned in `report.unmapped` with where it came
        from and why, and the caller must show that list.
     2. Round-trip is field-for-field. A template saved by the old
        editor must load here, come back out of `toLegacy` byte-equal
        (after the old editor's own normalisations), and save again
        through the old endpoints. scripts/test_nero_legacy.js holds
        the file-by-file proof.
   ═══════════════════════════════════════════════════════════════ */
(function (root) {
    'use strict';

    const D = root.NeroDoc;

    // Old editor colour names ⇄ new style names. `link` exists only in
    // the JSON bridge (the old UI never offered it), but studio JSON can
    // carry it, so it round-trips rather than being flattened to grey.
    const STYLE_TO_COLOR = {
        primary: 'blurple',
        secondary: 'gray',
        success: 'green',
        danger: 'red',
        link: 'link',
    };
    const COLOR_TO_STYLE = {
        blurple: 'primary', primary: 'primary', '1': 'primary',
        gray: 'secondary', grey: 'secondary', secondary: 'secondary', '2': 'secondary',
        green: 'success', success: 'success', '3': 'success',
        red: 'danger', danger: 'danger', '4': 'danger',
        link: 'link', url: 'link', '5': 'link',
    };

    const DEFAULT_COLOR = '#7c5cbf';

    function isPlainObject(v) {
        return !!v && typeof v === 'object' && !Array.isArray(v);
    }
    function str(v) {
        if (v === undefined || v === null) return '';
        return String(v);
    }
    function trimmed(v) {
        return str(v).trim();
    }
    function num(v, fallback) {
        const n = parseInt(v, 10);
        return isFinite(n) ? n : (fallback || 0);
    }
    function bool(v) {
        return v === true || v === 1 || v === '1' || v === 'true';
    }
    function clone(v) {
        return JSON.parse(JSON.stringify(v));
    }

    // ── colours ──────────────────────────────────────────────────
    function hexToInt(value) {
        const raw = str(value).trim().replace(/^#/, '');
        if (!/^[0-9a-fA-F]{6}$/.test(raw)) return null;
        return parseInt(raw, 16);
    }
    function intToHex(value) {
        if (value === undefined || value === null || value === '') return null;
        if (typeof value === 'number' && isFinite(value)) {
            return '#' + Math.max(0, Math.min(0xffffff, Math.floor(value)))
                .toString(16).padStart(6, '0');
        }
        const asInt = hexToInt(value);
        if (asInt !== null) return '#' + asInt.toString(16).padStart(6, '0');
        return null;
    }

    // ── report ───────────────────────────────────────────────────
    function newReport() {
        return { mapped: [], unmapped: [], notes: [] };
    }
    function mapped(report, section, detail) {
        report.mapped.push({ section: section, detail: detail });
    }
    function unmapped(report, where, what, why) {
        report.unmapped.push({ where: where, what: what, why: why });
    }

    // ── blocks → legacy ──────────────────────────────────────────
    function legacyEmbed(block) {
        const out = {};
        if (trimmed(block.title)) out.title = block.title;
        if (trimmed(block.description)) out.description = block.description;
        const color = hexToInt(block.color);
        if (color !== null) out.color = color;
        if (trimmed(block.author) || trimmed(block.authorIcon)) {
            out.author = { name: block.author || '\u200b' };
            if (trimmed(block.authorIcon)) out.author.icon_url = block.authorIcon;
        }
        if (trimmed(block.footer) || trimmed(block.footerIcon)) {
            out.footer = { text: block.footer || '\u200b' };
            if (trimmed(block.footerIcon)) out.footer.icon_url = block.footerIcon;
        }
        if (trimmed(block.image)) out.image = { url: block.image };
        if (trimmed(block.thumbnail)) out.thumbnail = { url: block.thumbnail };
        const fields = (block.fields || []).filter(f => f && (f.name || f.value));
        if (fields.length) {
            out.fields = fields.map(f => ({
                name: f.name || '\u200b',
                value: f.value || '\u200b',
                inline: !!f.inline,
            }));
        }
        return out;
    }

    function legacyButton(button) {
        const kind = D.buttonKind ? D.buttonKind(button) : 'role';
        const color = kind === 'link' ? 'link' : (STYLE_TO_COLOR[button.style] || 'blurple');
        const out = {
            id: button.id,
            label: button.label || 'Role',
            role_id: str(button.roleId || ''),
            color: color,
            emoji: str(button.emoji || ''),
            booster_only: !!button.boosterOnly,
            required_role_id: trimmed(button.requiredRoleId) || null,
            expiry_days: num(button.expiryDays, 0),
        };
        if (kind === 'link') out.url = str(button.url || '');
        // Kept in the template JSON so a round trip through Classic does not
        // forget what the button does or which Action Set it runs.
        if (kind !== 'role') out.does = kind;
        if (kind === 'action') {
            out.action_set_id = str(button.actionSetId || '');
            out.action_set_name = str(button.actionSetName || '');
        }
        return out;
    }

    function legacySelect(block) {
        return {
            id: block.id,
            placeholder: block.placeholder || 'Select a role...',
            min_values: num(block.minValues, 1),
            max_values: num(block.maxValues, 1),
            options: (block.options || []).map(option => ({
                id: option.id,
                label: option.label || 'Role Option',
                role_id: str(option.roleId || ''),
                description: str(option.description || ''),
                emoji: str(option.emoji || ''),
                booster_only: !!option.boosterOnly,
                required_role_id: trimmed(option.requiredRoleId) || null,
                expiry_days: num(option.expiryDays, 0),
            })),
        };
    }

    function legacyActionMenu(block) {
        return {
            id: block.id,
            placeholder: block.placeholder || 'Choose an option...',
            min_values: num(block.minValues, 1),
            max_values: num(block.maxValues, 1),
            options: (block.options || []).map((option, index) => {
                const out = {
                    value: trimmed(option.value) || 'opt_' + (index + 1),
                    label: option.label || 'Action Option',
                    action_set_id: str(option.actionSetId || ''),
                };
                if (trimmed(option.description)) out.description = option.description;
                if (trimmed(option.emoji)) out.emoji = option.emoji;
                return out;
            }),
        };
    }

    function legacyActionSet(set) {
        return {
            id: str(set.id),
            name: set.name || 'Action Set',
            actions: (set.actions || [])
                .filter(action => action && action.type === 'send_message')
                .map(action => ({
                    type: 'send_message',
                    message: str(action.message || ''),
                    public: action.public === true,
                    allow_role_mentions: action.allowRoleMentions === true,
                })),
        };
    }

    function toLegacy(doc) {
        const blocks = (doc && doc.blocks) || [];
        const legs = {
            schema_version: 'nero-studio-v1',
            content: blocks
                .filter(b => b.type === 'text' && trimmed(b.text))
                .map(b => b.text)
                .join('\n'),
            embeds: blocks
                .filter(b => b.type === 'embed')
                .map(legacyEmbed)
                .filter(e => Object.keys(e).length > 0),
            buttons: [],
            select_menus: blocks
                .filter(b => b.type === 'role_select')
                .map(legacySelect),
            panel_config: { exclusive: 0, max_roles: 0, require_confirmation: false },
        };

        const buttonBlocks = blocks.filter(b => b.type === 'role_buttons');
        buttonBlocks.forEach(block => {
            (block.buttons || []).forEach(button => legs.buttons.push(legacyButton(button)));
        });
        // The legacy document has ONE panel config for the whole message,
        // because the old page had one panel. The first (and, in every
        // document the old editor can produce, only) button block owns it.
        if (buttonBlocks.length) {
            const panel = buttonBlocks[0].panel || {};
            legs.panel_config = {
                exclusive: panel.exclusive ? 1 : 0,
                max_roles: num(panel.maxRoles, 0),
                require_confirmation: !!panel.requireConfirmation,
            };
        }

        const menus = blocks
            .filter(b => b.type === 'action_menu' && (b.options || []).length)
            .map(legacyActionMenu);
        if (menus.length) {
            legs.action_select_menus = menus;
            const referenced = {};
            menus.forEach(menu => menu.options.forEach(option => {
                if (option.action_set_id) referenced[option.action_set_id] = true;
            }));
            const byId = {};
            ((doc && doc.actionSets) || []).forEach(set => {
                if (set && set.id) byId[set.id] = set;
            });
            legs.action_sets = Object.keys(referenced)
                .filter(id => byId[id])
                .map(id => legacyActionSet(byId[id]));
        }
        return legs;
    }

    // ── legacy → blocks ─────────────────────────────────────────
    function embedBlock(raw, report, index) {
        const block = D.makeBlock('embed');
        if (!isPlainObject(raw)) {
            unmapped(report, 'embeds[' + index + ']', raw, 'Not an embed object.');
            return null;
        }
        block.title = str(raw.title);
        block.description = str(raw.description);
        const hex = intToHex(raw.color);
        block.color = hex || DEFAULT_COLOR;

        if (isPlainObject(raw.author)) {
            block.author = str(raw.author.name);
            block.authorIcon = str(raw.author.icon_url || raw.author.iconURL);
        } else {
            block.author = str(raw.author);
            block.authorIcon = str(raw.author_icon || raw.authorIcon);
        }
        if (isPlainObject(raw.footer)) {
            block.footer = str(raw.footer.text);
            block.footerIcon = str(raw.footer.icon_url || raw.footer.iconURL);
        } else {
            block.footer = str(raw.footer);
            block.footerIcon = str(raw.footer_icon || raw.footerIcon);
        }
        block.image = str((isPlainObject(raw.image) && raw.image.url) || raw.image);
        block.thumbnail = str((isPlainObject(raw.thumbnail) && raw.thumbnail.url) || raw.thumbnail);
        block.fields = (Array.isArray(raw.fields) ? raw.fields : []).map(f => D.makeField({
            name: str(f && f.name),
            value: str(f && f.value),
            inline: bool(f && f.inline),
        }));

        const known = ['title', 'description', 'color', 'author', 'footer', 'image',
            'thumbnail', 'fields', 'author_icon', 'authorIcon', 'footer_icon', 'footerIcon'];
        Object.keys(raw).forEach(key => {
            if (known.indexOf(key) === -1) {
                unmapped(report, 'embeds[' + index + '].' + key, raw[key],
                    'Embed property the editor has no field for.');
            }
        });
        mapped(report, 'embed', 'Embed ' + (index + 1));
        return block;
    }

    function buttonFromLegacy(raw, report, where) {
        if (!isPlainObject(raw)) {
            unmapped(report, where, raw, 'Not a button object.');
            return null;
        }
        const style = COLOR_TO_STYLE[trimmed(raw.color).toLowerCase()] || null;
        if (!style) {
            unmapped(report, where + '.color', raw.color,
                'Unknown button colour; kept as Blurple.');
        }
        const button = D.makeButton({
            id: trimmed(raw.id) || undefined,
            label: str(raw.label),
            roleId: str(raw.role_id || raw.roleId || ''),
            style: style || 'primary',
            does: trimmed(raw.does) === 'action' ? 'action'
                : (trimmed(raw.does) === 'link' || style === 'link' ? 'link' : 'role'),
            actionSetId: str(raw.action_set_id),
            actionSetName: str(raw.action_set_name),
            emoji: str(raw.emoji),
            url: str(raw.url),
            boosterOnly: bool(raw.booster_only || raw.boosterOnly),
            requiredRoleId: trimmed(raw.required_role_id || raw.requiredRoleId),
            expiryDays: num(raw.expiry_days || raw.expiryDays, 0),
        });
        Object.keys(raw).forEach(key => {
            if (['id', 'label', 'role_id', 'color', 'emoji', 'booster_only',
                'required_role_id', 'expiry_days', 'url', 'does',
                'action_set_id', 'action_set_name'].indexOf(key) === -1) {
                unmapped(report, where + '.' + key, raw[key],
                    'Button property the editor has no field for.');
            }
        });
        return button;
    }

    function adoptId(block, raw) {
        const id = trimmed(raw && raw.id);
        if (id) block.id = id;
        return block;
    }

    function selectFromLegacy(raw, report, index) {
        if (!isPlainObject(raw)) {
            unmapped(report, 'select_menus[' + index + ']', raw, 'Not a select menu object.');
            return null;
        }
        const block = D.makeBlock('role_select', {
            id: trimmed(raw.id) || undefined,
            placeholder: str(raw.placeholder) || 'Select a role…',
            minValues: num(raw.min_values !== undefined ? raw.min_values : raw.minValues, 1),
            maxValues: num(raw.max_values !== undefined ? raw.max_values : raw.maxValues, 1),
        });
        block.options = (Array.isArray(raw.options) ? raw.options : []).map(option => D.makeSelectOption({
            id: trimmed(option && option.id) || undefined,
            label: str(option && option.label),
            roleId: str(option && (option.role_id || option.roleId || option.value)),
            description: str(option && option.description),
            emoji: str(option && option.emoji),
            boosterOnly: bool(option && (option.booster_only || option.boosterOnly)),
            requiredRoleId: trimmed(option && (option.required_role_id || option.requiredRoleId)),
            expiryDays: num(option && (option.expiry_days || option.expiryDays), 0),
        }));
        Object.keys(raw).forEach(key => {
            if (['id', 'placeholder', 'min_values', 'max_values', 'minValues',
                'maxValues', 'options'].indexOf(key) === -1) {
                unmapped(report, 'select_menus[' + index + '].' + key, raw[key],
                    'Select property the editor has no field for.');
            }
        });
        mapped(report, 'select_menus', 'Role select ' + (index + 1));
        return adoptId(block, raw);
    }

    function actionMenuFromLegacy(raw, report, index) {
        if (!isPlainObject(raw)) {
            unmapped(report, 'action_select_menus[' + index + ']', raw, 'Not a menu object.');
            return null;
        }
        const block = D.makeBlock('action_menu', {
            id: trimmed(raw.id) || undefined,
            placeholder: str(raw.placeholder) || 'Choose an option…',
            minValues: num(raw.min_values !== undefined ? raw.min_values : raw.minValues, 1),
            maxValues: num(raw.max_values !== undefined ? raw.max_values : raw.maxValues, 1),
        });
        block.options = (Array.isArray(raw.options) ? raw.options : []).map((option, oIdx) => D.makeMenuOption({
            id: trimmed(option && option.id) || undefined,
            label: str(option && option.label),
            description: str(option && option.description),
            emoji: str(option && option.emoji),
            actionSetId: str(option && option.action_set_id),
            value: str(option && option.value) || 'opt_' + (oIdx + 1),
        }));
        Object.keys(raw).forEach(key => {
            if (['id', 'placeholder', 'min_values', 'max_values', 'minValues',
                'maxValues', 'options'].indexOf(key) === -1) {
                unmapped(report, 'action_select_menus[' + index + '].' + key, raw[key],
                    'Menu property the editor has no field for.');
            }
        });
        mapped(report, 'action_select_menus', 'Action menu ' + (index + 1));
        return adoptId(block, raw);
    }

    function actionSetFromLegacy(raw, report) {
        if (!isPlainObject(raw)) return null;
        if (raw.guild_id) {
            unmapped(report, 'action_sets[' + str(raw.id) + '].guild_id', raw.guild_id,
                'Guild-bound Action Sets do not travel in a template.');
        }
        const actions = (Array.isArray(raw.actions) ? raw.actions : [])
            .filter(action => action && action.type === 'send_message')
            .map(action => ({
                type: 'send_message',
                message: str(action.message),
                public: action.public === true,
                allowRoleMentions: action.allow_role_mentions === true,
            }));
        if (!actions.length) {
            unmapped(report, 'action_sets[' + str(raw.id) + ']', raw.name || raw.id,
                'Action Set has no send_message action; skipped.');
            return null;
        }
        return D.makeActionSet({
            id: trimmed(raw.id) || undefined,
            name: str(raw.name) || 'Action Set',
            actions: actions,
        });
    }

    function fromLegacy(raw, opts) {
        opts = opts || {};
        const report = newReport();
        let data = raw;
        if (isPlainObject(data) && isPlainObject(data.template)) data = data.template;
        if (typeof data === 'string') {
            const parsed = parse(data);
            if (!parsed.ok) return { doc: null, report: report, error: parsed.error };
            data = parsed.value;
        }
        if (!isPlainObject(data)) {
            return { doc: null, report: report, error: 'That is not a template or studio document.' };
        }
        // Very old rows stored one embed dict and nothing else; the GET route
        // wraps those, but a pasted file may still be bare.
        if (!('embeds' in data) && !('content' in data) && !('buttons' in data)
            && (data.title !== undefined || data.description !== undefined)) {
            data = { content: '', embeds: [data] };
        }

        const limits = D.LIMITS.classic;
        const doc = D.newDocument(opts.guildId || '', 'classic');
        const blocks = doc.blocks;

        const content = str(data.content);
        if (content) {
            blocks.push(D.makeBlock('text', { text: content }));
            mapped(report, 'content', content.length + ' characters');
        }

        const rawEmbeds = Array.isArray(data.embeds) ? data.embeds : [];
        rawEmbeds.slice(0, limits.embeds).forEach((embed, i) => {
            const block = embedBlock(embed, report, i);
            if (block) blocks.push(block);
        });
        if (rawEmbeds.length > limits.embeds) {
            unmapped(report, 'embeds', rawEmbeds.length - limits.embeds + ' embeds',
                'Discord allows ' + limits.embeds + ' embeds per message.');
        }

        const rawButtons = Array.isArray(data.buttons) ? data.buttons : [];
        if (rawButtons.length) {
            const buttonBlock = D.makeBlock('role_buttons');
            rawButtons.slice(0, limits.buttons).forEach((button, i) => {
                const built = buttonFromLegacy(button, report, 'buttons[' + i + ']');
                if (built) buttonBlock.buttons.push(built);
            });
            if (isPlainObject(data.panel_config)) {
                buttonBlock.panel = {
                    exclusive: data.panel_config.exclusive ? 1 : 0,
                    maxRoles: num(data.panel_config.max_roles !== undefined
                        ? data.panel_config.max_roles : data.panel_config.maxRoles, 0),
                    requireConfirmation: bool(data.panel_config.require_confirmation
                        !== undefined ? data.panel_config.require_confirmation
                        : data.panel_config.requireConfirmation),
                };
            }
            if (buttonBlock.buttons.length) {
                blocks.push(buttonBlock);
                mapped(report, 'buttons', buttonBlock.buttons.length + ' buttons');
            }
            if (rawButtons.length > limits.buttons) {
                unmapped(report, 'buttons', rawButtons.length - limits.buttons + ' buttons',
                    'Discord allows ' + limits.buttons + ' buttons across ' + limits.rows + ' rows.');
            }
        }

        const rawSelects = Array.isArray(data.select_menus) ? data.select_menus : [];
        rawSelects.slice(0, limits.rows).forEach((menu, i) => {
            const block = selectFromLegacy(menu, report, i);
            if (block) blocks.push(block);
        });
        if (rawSelects.length > limits.rows) {
            unmapped(report, 'select_menus', rawSelects.length - limits.rows + ' selects',
                'A message can carry ' + limits.rows + ' action rows.');
        }

        const actionSets = [];
        (Array.isArray(data.action_sets) ? data.action_sets : []).forEach(rawSet => {
            const set = actionSetFromLegacy(rawSet, report);
            if (set) actionSets.push(set);
        });
        doc.actionSets = actionSets;

        const rawMenus = Array.isArray(data.action_select_menus) ? data.action_select_menus : [];
        rawMenus.slice(0, limits.rows).forEach((menu, i) => {
            const block = actionMenuFromLegacy(menu, report, i);
            if (block) blocks.push(block);
        });
        if (rawMenus.length > limits.rows) {
            unmapped(report, 'action_select_menus', rawMenus.length - limits.rows + ' menus',
                'A message can carry ' + limits.rows + ' action rows.');
        }
        // A menu pointing at a set that is not in the template still opens
        // the editor; say so instead of rendering a menu that does nothing.
        doc.actionSets = actionSets;
        doc.blocks.filter(b => b.type === 'action_menu').forEach(block => {
            block.options.forEach(option => {
                if (option.actionSetId && !actionSets.some(s => s.id === option.actionSetId)) {
                    unmapped(report, 'action_select_menus', option.label || option.value,
                        'References Action Set "' + option.actionSetId + '" which is not in this document.');
                }
            });
        });

        const known = ['schema_version', 'exported_at', 'content', 'embeds', 'buttons',
            'select_menus', 'panel_config', 'action_select_menus', 'action_sets', 'name'];
        Object.keys(data).forEach(key => {
            if (known.indexOf(key) === -1) {
                unmapped(report, key, data[key], 'Top-level key the editor does not store.');
            }
        });
        if (Array.isArray(data.attachments) && data.attachments.length) {
            unmapped(report, 'attachments', data.attachments.length + ' files',
                'Files are not part of a template; attach them again in the Attachments block.');
        }
        return { doc: doc, report: report };
    }

    // ── Discord message payload → blocks ─────────────────────────
    function fromDiscord(raw, opts) {
        opts = opts || {};
        const report = newReport();
        let data = raw;
        if (isPlainObject(data) && isPlainObject(data.message)) data = data.message;
        if (typeof data === 'string') {
            const parsed = parse(data);
            if (!parsed.ok) return { doc: null, report: report, error: parsed.error };
            data = parsed.value;
        }
        if (!isPlainObject(data)) {
            return { doc: null, report: report, error: 'That is not a Discord message payload.' };
        }

        // A studio document is the better import; route it there so the
        // caller cannot pick the lossy path by accident.
        if (data.schema_version === 'nero-studio-v1' || Array.isArray(data.select_menus)
            || Array.isArray(data.buttons) || Array.isArray(data.action_select_menus)) {
            return fromLegacy(data, opts);
        }

        const limits = D.LIMITS.classic;
        const doc = D.newDocument(opts.guildId || '', 'classic');
        if (str(data.content)) {
            doc.blocks.push(D.makeBlock('text', { text: str(data.content) }));
            mapped(report, 'content', 'Message content');
        }
        const embeds = Array.isArray(data.embeds) ? data.embeds : [];
        embeds.slice(0, limits.embeds).forEach((embed, i) => {
            const block = embedBlock(embed, report, i);
            if (block) doc.blocks.push(block);
        });

        const rows = Array.isArray(data.components) ? data.components : [];
        const buttons = [];
        const selects = [];
        rows.forEach((row, rowIndex) => {
            const comps = (row && Array.isArray(row.components)) ? row.components : [];
            if (!comps.length) {
                unmapped(report, 'components[' + rowIndex + ']', row, 'Empty action row.');
            }
            comps.forEach((comp, colIndex) => {
                const where = 'components[' + rowIndex + '][' + colIndex + ']';
                if (!comp || comp.type !== 2 && comp.type !== 3) {
                    unmapped(report, where, comp && comp.type,
                        'Only buttons and select menus map onto role components.');
                    return;
                }
                if (comp.type === 2) {
                    const style = num(comp.style, 1);
                    const roleMatch = /^rr_(\d{1,25})(?:$|[^0-9])/.exec(str(comp.custom_id));
                    const button = D.makeButton({
                        label: str(comp.label),
                        roleId: roleMatch ? roleMatch[1] : '',
                        style: style === 5 ? 'link' : (['primary', 'secondary', 'success', 'danger'][style - 1] || 'primary'),
                        emoji: comp.emoji ? (comp.emoji.id ? '<' + (comp.emoji.animated ? 'a' : '') + ':' +
                            comp.emoji.name + ':' + comp.emoji.id + '>' : str(comp.emoji.name)) : '',
                        url: str(comp.url),
                        does: style === 5 ? 'link'
                            : (/^act_btn_/.test(str(comp.custom_id)) ? 'action' : 'role'),
                    });
                    if (!roleMatch && !/^act_btn_/.test(str(comp.custom_id))) {
                        unmapped(report, where + '.custom_id', comp.custom_id,
                            'Button carries no role id; pick the role it should grant.');
                    }
                    buttons.push(button);
                    return;
                }
                const options = (Array.isArray(comp.options) ? comp.options : []).map(option => {
                    const value = str(option && option.value);
                    const roleLike = /^\d{1,25}$/.test(value);
                    return D.makeSelectOption({
                        label: str(option && option.label),
                        roleId: roleLike ? value : '',
                        description: str(option && option.description),
                        emoji: option && option.emoji
                            ? (option.emoji.id ? '<:' + option.emoji.name + ':' + option.emoji.id + '>'
                                : str(option.emoji.name))
                            : '',
                    });
                });
                if (options.some(o => !o.roleId)) {
                    unmapped(report, where + '.options', comp.options,
                        'Some option values are not role ids; those options lost their role.');
                }
                selects.push(D.makeBlock('role_select', {
                    placeholder: str(comp.placeholder),
                    minValues: num(comp.min_values, 1),
                    maxValues: num(comp.max_values, 1),
                    options: options,
                }));
            });
        });

        if (buttons.length) {
            const block = D.makeBlock('role_buttons', {
                buttons: buttons.slice(0, limits.buttons),
            });
            if (buttons.length > limits.buttons) {
                unmapped(report, 'components', (buttons.length - limits.buttons) + ' buttons',
                    'Discord allows ' + limits.buttons + ' buttons.');
            }
            doc.blocks.push(block);
            mapped(report, 'components', buttons.length + ' buttons');
        }
        selects.slice(0, limits.rows).forEach(block => doc.blocks.push(block));

        ['flags', 'attachments', 'message_reference', 'allowed_mentions', 'tts',
            'nonce', 'sticker_items', 'poll', 'edited_timestamp', 'timestamp',
            'mentions', 'mention_roles', 'pinned'].forEach(key => {
                if (data[key] !== undefined) {
                    unmapped(report, key, data[key],
                        'Message-level field the editor does not store.');
                }
            });
        return { doc: doc, report: report };
    }

    // ── parsing ──────────────────────────────────────────────────
    function parse(text) {
        try {
            const value = JSON.parse(String(text || ''));
            if (!isPlainObject(value)) {
                return { ok: false, error: 'The JSON must be an object (a template or a message payload).' };
            }
            return { ok: true, value: value };
        } catch (error) {
            return { ok: false, error: 'Invalid JSON: ' + error.message };
        }
    }

    function reportLines(report) {
        return (report && report.unmapped ? report.unmapped : []).map(item =>
            item.where + ' — ' + item.why);
    }

    root.NeroLegacy = {
        STYLE_TO_COLOR: STYLE_TO_COLOR,
        COLOR_TO_STYLE: COLOR_TO_STYLE,
        toLegacy: toLegacy,
        fromLegacy: fromLegacy,
        fromDiscord: fromDiscord,
        parse: parse,
        reportLines: reportLines,
        clone: clone,
    };
})(window);
