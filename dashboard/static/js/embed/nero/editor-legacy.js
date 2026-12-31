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
     importText(text, opts)     pasted JSON → { ok, doc, report } or { ok: false, error } (never an empty doc)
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
    function eqJSON(a, b) {
        return JSON.stringify(a) === JSON.stringify(b);
    }

    // ── colours ──────────────────────────────────────────────────
    function hexToInt(value) {
        const raw = str(value).trim().toLowerCase().replace(/^#/, '');
        if (COLOR_HEX[raw] !== undefined) return COLOR_HEX[raw];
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
        // `unmapped` = what really cannot survive a save. `kept` = values the
        // editor has no input for but writes back untouched, so a save never
        // eats them. `diff` = the result of an unchanged round trip of the row
        // that was loaded (empty means the row survives exactly).
        return { mapped: [], unmapped: [], kept: [], notes: [], diff: [], blocked: false };
    }
    function mapped(report, section, detail) {
        report.mapped.push({ section: section, detail: detail });
    }
    function unmapped(report, where, what, why, blocking) {
        report.unmapped.push({ where: where, what: what, why: why, blocking: !!blocking });
        if (blocking) report.blocked = true;
    }
    function kept(report, where, what) {
        report.kept.push({ where: where, what: what });
    }

    // ── what has no input is still kept ──────────────────────────
    // Every entity remembers the JSON it was built from and the canonical
    // legacy object it produced at that moment. Serializing starts from the
    // original JSON and replaces only what the editor actually changed, so
    // keys with no input, keys nobody knows about, and the exact shape a row
    // used (string vs object author, colour name, flat single embed) all come
    // back out the way they went in.
    function remember(entity, raw, canonicalFn) {
        if (isPlainObject(raw)) entity.legacyRaw = clone(raw);
        entity.legacyBase = canonicalFn(entity);
        return entity;
    }

    function reapply(out, raw, base, canon) {
        const keys = {};
        Object.keys(base || {}).forEach(key => { keys[key] = true; });
        Object.keys(canon || {}).forEach(key => { keys[key] = true; });
        Object.keys(keys).forEach(key => {
            const inBase = !!base && key in base;
            const inCanon = !!canon && key in canon;
            if (!inCanon) {
                delete out[key];
                return;
            }
            const rawVal = raw ? raw[key] : undefined;
            const canonVal = canon[key];
            const unchanged = inBase && eqJSON(base[key], canonVal)
                // A list the editor had to shorten (Discord's limits) must not
                // be restored from the row: the extra entries cannot be edited,
                // and putting them back would make the template unsendable.
                && !(Array.isArray(rawVal) && Array.isArray(canonVal)
                    && rawVal.length !== canonVal.length);
            if (unchanged && rawVal !== undefined) {
                out[key] = clone(rawVal);
                return;
            }
            if (unchanged && !inBase) return;
            // A key the row never had, whose value the editor never touched:
            // do not invent it (that is what makes a flat row come back flat).
            if (unchanged && raw && raw[key] === undefined) {
                delete out[key];
                return;
            }
            out[key] = clone(canonVal);
        });
        return out;
    }

    function mergeEntity(entity, canonicalFn) {
        const canon = canonicalFn(entity);
        if (!isPlainObject(entity.legacyRaw) || !isPlainObject(entity.legacyBase)) return canon;
        return reapply(clone(entity.legacyRaw), entity.legacyRaw, entity.legacyBase, canon);
    }

    // Where two legacy documents differ, path by path. Used by the tests, the
    // audit script and the "cannot overwrite this" guard.
    function diffLegacy(before, after, path) {
        const out = [];
        const here = path || '';
        const isObj = isPlainObject(before) && isPlainObject(after);
        if (isObj) {
            Object.keys(before).forEach(key => {
                const where = here ? here + '.' + key : key;
                if (!(key in after)) out.push({ path: where, before: before[key], after: undefined, kind: 'removed' });
                else out.push.apply(out, diffLegacy(before[key], after[key], where));
            });
            Object.keys(after).forEach(key => {
                if (key in before) return;
                const where = here ? here + '.' + key : key;
                out.push({ path: where, before: undefined, after: after[key], kind: 'added' });
            });
            return out;
        }
        if (Array.isArray(before) && Array.isArray(after)) {
            const length = Math.max(before.length, after.length);
            for (let i = 0; i < length; i += 1) {
                const where = here + '[' + i + ']';
                if (i >= before.length) out.push({ path: where, before: undefined, after: after[i], kind: 'added' });
                else if (i >= after.length) out.push({ path: where, before: before[i], after: undefined, kind: 'removed' });
                else out.push.apply(out, diffLegacy(before[i], after[i], where));
            }
            return out;
        }
        if (!eqJSON(before, after)) {
            out.push({ path: here || '(root)', before: before, after: after, kind: 'changed' });
        }
        return out;
    }

    // ── blocks → legacy ──────────────────────────────────────────
    // Old colour names the bot itself accepts (cogs/embedbuilder.py
    // parse_color), so a row written as "red" keeps reading as red.
    const COLOR_HEX = {
        blurple: 0x5865f2, red: 0xe74c3c, blue: 0x3498db, green: 0x2ecc71,
        gold: 0xf1c40f, purple: 0x9b59b6, orange: 0xe67e22, pink: 0xe91e63,
        white: 0xffffff, black: 0x000000, teal: 0x1abc9c, yellow: 0xfee75c,
    };

    // ── the shape the editor would write from scratch ────────────
    function canonicalField(field) {
        return {
            name: field.name || '\u200b',
            value: field.value || '\u200b',
            inline: !!field.inline,
        };
    }

    function canonicalEmbed(block) {
        const out = {};
        if (trimmed(block.title)) out.title = block.title;
        if (trimmed(block.titleUrl)) out.url = block.titleUrl;
        if (trimmed(block.description)) out.description = block.description;
        if (trimmed(block.timestamp)) out.timestamp = block.timestamp;
        const color = hexToInt(block.color);
        if (color !== null) out.color = color;
        if (trimmed(block.author) || trimmed(block.authorIcon) || trimmed(block.authorUrl)) {
            out.author = { name: block.author || '\u200b' };
            if (trimmed(block.authorUrl)) out.author.url = block.authorUrl;
            if (trimmed(block.authorIcon)) out.author.icon_url = block.authorIcon;
        }
        if (trimmed(block.footer) || trimmed(block.footerIcon)) {
            out.footer = { text: block.footer || '\u200b' };
            if (trimmed(block.footerIcon)) out.footer.icon_url = block.footerIcon;
        }
        if (trimmed(block.image)) out.image = { url: block.image };
        if (trimmed(block.thumbnail)) out.thumbnail = { url: block.thumbnail };
        const fields = (block.fields || []).filter(f => f && (f.name || f.value || f.legacyRaw));
        if (fields.length) out.fields = fields.map(f => mergeEntity(f, canonicalField));
        return out;
    }
    function legacyEmbed(block) {
        return mergeEntity(block, canonicalEmbed);
    }

    function canonicalButton(button) {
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
    function legacyButton(button) {
        return mergeEntity(button, canonicalButton);
    }

    function canonicalSelectOption(option) {
        return {
            id: option.id,
            label: option.label || 'Role Option',
            role_id: str(option.roleId || ''),
            description: str(option.description || ''),
            emoji: str(option.emoji || ''),
            booster_only: !!option.boosterOnly,
            required_role_id: trimmed(option.requiredRoleId) || null,
            expiry_days: num(option.expiryDays, 0),
        };
    }

    function canonicalSelect(block) {
        return {
            id: block.id,
            placeholder: block.placeholder || 'Select a role...',
            min_values: num(block.minValues, 1),
            max_values: num(block.maxValues, 1),
            options: (block.options || []).map(option => mergeEntity(option, canonicalSelectOption)),
        };
    }
    function legacySelect(block) {
        return mergeEntity(block, canonicalSelect);
    }

    function canonicalMenuOption(option, index) {
        const out = {
            value: trimmed(option.value) || 'opt_' + (index + 1),
            label: option.label || 'Action Option',
            action_set_id: str(option.actionSetId || ''),
        };
        if (trimmed(option.description)) out.description = option.description;
        if (trimmed(option.emoji)) out.emoji = option.emoji;
        return out;
    }

    function canonicalActionMenu(block) {
        return {
            id: block.id,
            placeholder: block.placeholder || 'Choose an option...',
            min_values: num(block.minValues, 1),
            max_values: num(block.maxValues, 1),
            options: (block.options || []).map((option, index) =>
                mergeEntity(option, o => canonicalMenuOption(o, index))),
        };
    }
    function legacyActionMenu(block) {
        return mergeEntity(block, canonicalActionMenu);
    }

    function canonicalAction(action) {
        return {
            type: 'send_message',
            message: str(action.message || ''),
            public: action.public === true,
            allow_role_mentions: action.allowRoleMentions === true,
        };
    }

    function canonicalActionSet(set) {
        return {
            id: str(set.id),
            name: set.name || 'Action Set',
            actions: (set.actions || [])
                .filter(action => action && action.type === 'send_message')
                .map(action => mergeEntity(action, canonicalAction)),
        };
    }
    function legacyActionSet(set) {
        return mergeEntity(set, canonicalActionSet);
    }

    // The whole document, in the shape the old editor stores.
    function canonicalDocument(doc) {
        const blocks = (doc && doc.blocks) || [];
        const out = {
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
            (block.buttons || []).forEach(button => out.buttons.push(legacyButton(button)));
        });
        // The legacy document has ONE panel config for the whole message,
        // because the old page had one panel. The first (and, in every
        // document the old editor can produce, only) button block owns it.
        if (buttonBlocks.length) {
            const panel = buttonBlocks[0].panel || {};
            out.panel_config = {
                exclusive: panel.exclusive ? 1 : 0,
                max_roles: num(panel.maxRoles, 0),
                require_confirmation: !!panel.requireConfirmation,
            };
        }

        const menus = blocks
            .filter(b => b.type === 'action_menu' && (b.options || []).length)
            .map(legacyActionMenu);
        if (menus.length) {
            out.action_select_menus = menus;
            const referenced = {};
            menus.forEach(menu => menu.options.forEach(option => {
                if (option.action_set_id) referenced[option.action_set_id] = true;
            }));
            const byId = {};
            ((doc && doc.actionSets) || []).forEach(set => {
                if (set && set.id) byId[set.id] = set;
            });
            out.action_sets = Object.keys(referenced)
                .filter(id => byId[id])
                .map(id => legacyActionSet(byId[id]));
        }
        return out;
    }

    // What goes to Discord. toLegacy() keeps a stored row's own shape (bare
    // embed, colour names, string footer) so a re-save changes nothing; the
    // send route needs a wrapped message and Discord needs real objects.
    function wireEmbed(embed) {
        const out = Object.assign({}, embed);
        if (typeof out.color === 'string') {
            const name = out.color.trim().toLowerCase();
            const hex = /^#?[0-9a-f]{6}$/.test(name) ? parseInt(name.replace('#', ''), 16) : null;
            out.color = hex !== null ? hex : COLOR_HEX[name] !== undefined ? COLOR_HEX[name] : COLOR_HEX.blurple;
        }
        if (typeof out.footer === 'string') out.footer = { text: out.footer };
        if (typeof out.author === 'string') out.author = { name: out.author };
        ['image', 'thumbnail'].forEach(key => {
            if (typeof out[key] === 'string') out[key] = { url: out[key] };
        });
        return out;
    }

    function toSendPayload(doc) {
        let legacy = toLegacy(doc);
        if (doc && doc.legacyShape === 'flat' && !Array.isArray(legacy.embeds)) {
            legacy = { content: '', embeds: [legacy] };
        }
        return Object.assign({}, legacy, { embeds: (legacy.embeds || []).map(wireEmbed) });
    }

    function toLegacy(doc) {
        const blocks = (doc && doc.blocks) || [];
        const canon = canonicalDocument(doc);

        // A document that never came from a row (a new message, a Discord
        // payload import) is written whole, exactly like the old editor does.
        if (!isPlainObject(doc) || !isPlainObject(doc.legacyRaw)) {
            const fresh = { schema_version: 'nero-studio-v1' };
            Object.keys(canon).forEach(key => { fresh[key] = canon[key]; });
            return fresh;
        }

        // A row stored as a single bare embed (very old /embed_create rows)
        // goes back out bare, so re-saving it does not change its shape.
        if (doc.legacyShape === 'flat') {
            const others = blocks.filter(b => b.type !== 'embed');
            const embeds = canon.embeds || [];
            const bare = embeds.length === 1 && !others.length && !canon.content
                && !(canon.buttons || []).length && !(canon.select_menus || []).length
                && !canon.action_select_menus && !((doc.actionSets || []).length);
            if (bare) return embeds[0];
            // The editor deliberately turned it into a full message.
            return canon;
        }

        return reapply(clone(doc.legacyRaw), doc.legacyRaw, doc.legacyBase, canon);
    }

    // ── legacy → blocks ─────────────────────────────────────────
    function embedBlock(raw, report, index) {
        const block = D.makeBlock('embed');
        if (!isPlainObject(raw)) {
            unmapped(report, 'embeds[' + index + ']', raw, 'Not an embed object.', true);
            return null;
        }
        block.title = str(raw.title);
        block.titleUrl = str(raw.url !== undefined ? raw.url : (raw.title_url || raw.titleUrl));
        block.description = str(raw.description);
        block.timestamp = str(raw.timestamp);
        const hex = intToHex(raw.color);
        block.color = hex || DEFAULT_COLOR;

        if (isPlainObject(raw.author)) {
            block.author = str(raw.author.name);
            block.authorIcon = str(raw.author.icon_url || raw.author.iconURL);
            block.authorUrl = str(raw.author.url);
        } else {
            block.author = str(raw.author);
            block.authorIcon = str(raw.author_icon || raw.authorIcon);
            block.authorUrl = str(raw.author_url || raw.authorUrl);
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
        block.fields = (Array.isArray(raw.fields) ? raw.fields : []).map(f => remember(D.makeField({
            name: str(f && f.name),
            value: str(f && f.value),
            inline: bool(f && f.inline),
        }), f, canonicalField));

        const known = ['title', 'description', 'color', 'author', 'footer', 'image',
            'thumbnail', 'fields', 'author_icon', 'authorIcon', 'footer_icon',
            'footerIcon', 'url', 'title_url', 'titleUrl', 'timestamp',
            'author_url', 'authorUrl'];
        Object.keys(raw).forEach(key => {
            if (known.indexOf(key) === -1) kept(report, 'embeds[' + index + '].' + key, raw[key]);
        });
        mapped(report, 'embed', 'Embed ' + (index + 1));
        return remember(block, raw, canonicalEmbed);
    }

    function buttonFromLegacy(raw, report, where) {
        if (!isPlainObject(raw)) {
            unmapped(report, where, raw, 'Not a button object.', true);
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
            if (['id', 'label', 'role_id', 'roleId', 'color', 'emoji', 'booster_only',
                'boosterOnly', 'required_role_id', 'requiredRoleId', 'expiry_days',
                'expiryDays', 'url', 'does', 'action_set_id', 'action_set_name'].indexOf(key) === -1) {
                kept(report, where + '.' + key, raw[key]);
            }
        });
        return remember(button, raw, canonicalButton);
    }

    function adoptId(block, raw) {
        const id = trimmed(raw && raw.id);
        if (id) block.id = id;
        return block;
    }

    function selectFromLegacy(raw, report, index) {
        if (!isPlainObject(raw)) {
            unmapped(report, 'select_menus[' + index + ']', raw, 'Not a select menu object.', true);
            return null;
        }
        const block = D.makeBlock('role_select', {
            id: trimmed(raw.id) || undefined,
            placeholder: str(raw.placeholder) || 'Select a role…',
            minValues: num(raw.min_values !== undefined ? raw.min_values : raw.minValues, 1),
            maxValues: num(raw.max_values !== undefined ? raw.max_values : raw.maxValues, 1),
        });
        block.options = (Array.isArray(raw.options) ? raw.options : []).map(option => remember(D.makeSelectOption({
            id: trimmed(option && option.id) || undefined,
            label: str(option && option.label),
            roleId: str(option && (option.role_id || option.roleId || option.value)),
            description: str(option && option.description),
            emoji: str(option && option.emoji),
            boosterOnly: bool(option && (option.booster_only || option.boosterOnly)),
            requiredRoleId: trimmed(option && (option.required_role_id || option.requiredRoleId)),
            expiryDays: num(option && (option.expiry_days || option.expiryDays), 0),
        }), option, canonicalSelectOption));
        Object.keys(raw).forEach(key => {
            if (['id', 'placeholder', 'min_values', 'max_values', 'minValues',
                'maxValues', 'options'].indexOf(key) === -1) {
                kept(report, 'select_menus[' + index + '].' + key, raw[key]);
            }
        });
        mapped(report, 'select_menus', 'Role select ' + (index + 1));
        return remember(adoptId(block, raw), raw, canonicalSelect);
    }

    function actionMenuFromLegacy(raw, report, index) {
        if (!isPlainObject(raw)) {
            unmapped(report, 'action_select_menus[' + index + ']', raw, 'Not a menu object.', true);
            return null;
        }
        const block = D.makeBlock('action_menu', {
            id: trimmed(raw.id) || undefined,
            placeholder: str(raw.placeholder) || 'Choose an option…',
            minValues: num(raw.min_values !== undefined ? raw.min_values : raw.minValues, 1),
            maxValues: num(raw.max_values !== undefined ? raw.max_values : raw.maxValues, 1),
        });
        block.options = (Array.isArray(raw.options) ? raw.options : []).map((option, oIdx) => remember(D.makeMenuOption({
            id: trimmed(option && option.id) || undefined,
            label: str(option && option.label),
            description: str(option && option.description),
            emoji: str(option && option.emoji),
            actionSetId: str(option && option.action_set_id),
            value: str(option && option.value) || 'opt_' + (oIdx + 1),
        }), option, o => canonicalMenuOption(o, oIdx)));
        Object.keys(raw).forEach(key => {
            if (['id', 'placeholder', 'min_values', 'max_values', 'minValues',
                'maxValues', 'options', 'row_index'].indexOf(key) === -1) {
                kept(report, 'action_select_menus[' + index + '].' + key, raw[key]);
            }
        });
        mapped(report, 'action_select_menus', 'Action menu ' + (index + 1));
        return remember(adoptId(block, raw), raw, canonicalActionMenu);
    }

    function actionSetFromLegacy(raw, report) {
        if (!isPlainObject(raw)) return null;
        if (raw.guild_id) {
            unmapped(report, 'action_sets[' + str(raw.id) + '].guild_id', raw.guild_id,
                'Guild-bound Action Sets do not travel in a template.', true);
        }
        const rawActions = Array.isArray(raw.actions) ? raw.actions : [];
        rawActions.forEach((action, i) => {
            if (action && action.type !== 'send_message') {
                unmapped(report, 'action_sets[' + str(raw.id) + '].actions[' + i + ']', action.type,
                    'Only send_message actions can be edited here.', true);
            }
        });
        const actions = rawActions
            .filter(action => action && action.type === 'send_message')
            .map(action => remember({
                type: 'send_message',
                message: str(action.message),
                public: action.public === true,
                allowRoleMentions: action.allow_role_mentions === true,
            }, action, canonicalAction));
        if (!actions.length) {
            unmapped(report, 'action_sets[' + str(raw.id) + ']', raw.name || raw.id,
                'Action Set has no send_message action; skipped.', true);
            return null;
        }
        return remember(D.makeActionSet({
            id: trimmed(raw.id) || undefined,
            name: str(raw.name) || 'Action Set',
            actions: actions,
        }), raw, canonicalActionSet);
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
        let bare = null;
        if (!('embeds' in data) && !('content' in data) && !('buttons' in data)
            && (data.title !== undefined || data.description !== undefined)) {
            bare = clone(data);
            data = { content: '', embeds: [data] };
        }
        // The row exactly as the database holds it, so an unchanged save can
        // be compared against it and written back in the same shape.
        const shape = bare || opts.shape === 'flat' ? 'flat' : 'wrapped';
        const storedRaw = clone(bare || (isPlainObject(opts.row) ? opts.row : data));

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
                'Discord allows ' + limits.embeds + ' embeds per message.', true);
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
                    'Discord allows ' + limits.buttons + ' buttons across ' + limits.rows + ' rows.', true);
            }
        }

        const rawSelects = Array.isArray(data.select_menus) ? data.select_menus : [];
        rawSelects.slice(0, limits.rows).forEach((menu, i) => {
            const block = selectFromLegacy(menu, report, i);
            if (block) blocks.push(block);
        });
        if (rawSelects.length > limits.rows) {
            unmapped(report, 'select_menus', rawSelects.length - limits.rows + ' selects',
                'A message can carry ' + limits.rows + ' action rows.', true);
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
                'A message can carry ' + limits.rows + ' action rows.', true);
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

        // The save route snapshots only the Action Sets a menu uses, so a row
        // carrying an unused one cannot be written back as it is. Say so.
        const usedSetIds = {};
        doc.blocks.filter(b => b.type === 'action_menu').forEach(block => {
            (block.options || []).forEach(option => {
                if (trimmed(option.actionSetId)) usedSetIds[option.actionSetId] = true;
            });
        });
        (Array.isArray(data.action_sets) ? data.action_sets : []).forEach(rawSet => {
            const id = trimmed(rawSet && rawSet.id);
            if (id && !usedSetIds[id]) {
                unmapped(report, 'action_sets[' + id + ']', id,
                    'No menu in this template uses this Action Set; a save keeps only the sets a menu uses.',
                    true);
            }
        });

        const known = ['schema_version', 'exported_at', 'content', 'embeds', 'buttons',
            'select_menus', 'panel_config', 'action_select_menus', 'action_sets', 'name'];
        Object.keys(data).forEach(key => {
            if (known.indexOf(key) === -1) kept(report, key, data[key]);
        });
        if (Array.isArray(data.attachments) && data.attachments.length) {
            unmapped(report, 'attachments', data.attachments.length + ' files',
                'Files are not part of a template; attach them again in the Attachments block.');
        }

        // Prove it: write the row back out unchanged and record every
        // difference. An empty list means saving this template changes
        // nothing the owner did not touch.
        doc.legacyShape = shape;
        doc.legacyRaw = clone(storedRaw);
        doc.legacyBase = canonicalDocument(doc);
        report.diff = diffLegacy(doc.legacyRaw, toLegacy(doc));
        if (report.diff.length) {
            unmapped(report, '(row)', report.diff.length + ' field(s)',
                'This row cannot be written back exactly as it is stored.', true);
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

    // ── import: one front door for pasted JSON ───────────────────
    // `importText` is what the JSON dialog calls. It never returns a document
    // that holds nothing, so a caller that only adopts `doc` on `ok` cannot
    // replace a draft with an empty one. Rejections say what was found.
    const EMBED_KEYS = ['title', 'description', 'url', 'timestamp', 'color', 'footer',
        'image', 'thumbnail', 'video', 'provider', 'author', 'fields'];
    const V2_FLAG = 1 << 15;

    function stripCodeFence(text) {
        const trimmed = String(text == null ? '' : text).replace(/^\uFEFF/, '').trim();
        const fenced = /^```[A-Za-z0-9_-]*[ \t]*\r?\n?([\s\S]*?)\r?\n?```$/.exec(trimmed);
        return fenced ? fenced[1].trim() : trimmed;
    }

    function importFail(error) { return { ok: false, error: error }; }

    function isV2Payload(value) {
        if (typeof value.flags === 'number' && (value.flags & V2_FLAG)) return true;
        return Array.isArray(value.components) &&
            value.components.some(c => isPlainObject(c) && c.type !== undefined && c.type !== 1);
    }

    function isStudioShaped(value) {
        return value.schema_version === 'nero-studio-v1' || Array.isArray(value.select_menus) ||
            Array.isArray(value.buttons) || Array.isArray(value.action_select_menus);
    }

    function keyList(value) {
        const keys = Object.keys(value);
        return keys.length ? keys.slice(0, 8).join(', ') + (keys.length > 8 ? ', …' : '') : 'none (it is empty)';
    }

    /** text → { ok, kind, label, route: 'legacy'|'discord', value, warnings } or { ok: false, error } */
    function classifyImport(text) {
        const cleaned = stripCodeFence(text);
        if (!cleaned) return importFail('The box is empty. Paste a message, an embed or a template first.');
        let value;
        try {
            value = JSON.parse(cleaned);
        } catch (error) {
            return importFail('Invalid JSON: ' + error.message);
        }
        const warnings = [];

        if (Array.isArray(value)) {
            if (!value.length) return importFail('The list is empty.');
            if (!value.every(isPlainObject)) return importFail('A list must contain embed objects only.');
            return { ok: true, kind: 'embeds', label: 'list of embeds', route: 'discord',
                value: { embeds: value }, warnings: warnings };
        }
        if (!isPlainObject(value)) {
            return importFail('The JSON must be an object (a message, an embed or a template) or a list of embeds.');
        }
        if (isStudioShaped(value)) {
            return { ok: true, kind: 'studio', label: 'template', route: 'legacy', value: value, warnings: warnings };
        }

        let data = value;
        let kind = 'message';
        let label = 'message';
        if (Array.isArray(value.messages)) {
            if (!value.messages.length) return importFail('This Discohook export has no messages.');
            const first = value.messages[0];
            data = isPlainObject(first) && isPlainObject(first.data) ? first.data : first;
            if (!isPlainObject(data)) return importFail('The first message in this export is not an object.');
            kind = 'discohook'; label = 'Discohook message';
            if (value.messages.length > 1) {
                warnings.push('Only the first of ' + value.messages.length + ' messages was imported.');
            }
        } else if (Array.isArray(value.backups)) {
            return importFail('This is a Discohook backup file (backups). Open one backup in Discohook and paste that message’s JSON instead.');
        } else if (isPlainObject(value.data) && value.content === undefined &&
                   !Array.isArray(value.embeds) && !Array.isArray(value.components)) {
            data = value.data; kind = 'discohook'; label = 'Discohook message';
        } else if (isPlainObject(value.message) && value.content === undefined &&
                   !Array.isArray(value.embeds) && !Array.isArray(value.components)) {
            data = value.message;
        }

        if (isV2Payload(data)) {
            return importFail('Components V2 messages cannot be imported yet. Your draft was not changed.');
        }
        const messageLike = typeof data.content === 'string' || Array.isArray(data.embeds) ||
            Array.isArray(data.components);
        if (messageLike) {
            // Discord rows only map through the Discord reader; the template
            // reader would keep them unchanged but show no buttons.
            const route = Array.isArray(data.components) ? 'discord' : 'legacy';
            return { ok: true, kind: kind, label: label, route: route, value: data, warnings: warnings };
        }
        if (EMBED_KEYS.some(key => data[key] !== undefined)) {
            return { ok: true, kind: 'embed', label: 'embed', route: 'discord',
                value: { embeds: [data] }, warnings: warnings };
        }
        return importFail('No message content found. Expected content, embeds, components or a single embed. ' +
            'This JSON has: ' + keyList(data) + '.');
    }

    /** text → { ok: true, doc, report, kind, label, warnings } or { ok: false, error, report? } */
    function importText(text, opts) {
        const found = classifyImport(text);
        if (!found.ok) return { ok: false, error: found.error, report: null };
        const result = found.route === 'legacy' ? fromLegacy(found.value, opts) : fromDiscord(found.value, opts);
        if (!result.doc) return { ok: false, error: result.error || 'Nothing to import.', report: result.report || null };
        if (!result.doc.blocks.length) {
            return { ok: false, report: result.report,
                error: 'Nothing could be imported: this ' + found.label + ' has no text, embed or components the editor understands.' };
        }
        return { ok: true, doc: result.doc, report: result.report, kind: found.kind,
            label: found.label, warnings: found.warnings };
    }

    root.NeroLegacy = {
        STYLE_TO_COLOR: STYLE_TO_COLOR,
        COLOR_TO_STYLE: COLOR_TO_STYLE,
        toLegacy: toLegacy, toSendPayload: toSendPayload,
        fromLegacy: fromLegacy,
        fromDiscord: fromDiscord,
        parse: parse,
        classifyImport: classifyImport, importText: importText, stripCodeFence: stripCodeFence,
        reportLines: reportLines,
        diffLegacy: diffLegacy,
        canonicalDocument: canonicalDocument,
        clone: clone,
    };
})(window);
