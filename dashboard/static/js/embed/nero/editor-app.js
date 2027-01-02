/* ═══════════════════════════════════════════════════════════════
   Nero message editor — the page's behaviour.

   Mounted as the page module `nero-editor-preview`
   (dashboard/templates/manage/embed_builder_preview.html) through
   nav-lifecycle.js, so it gets init(root, ctx) / destroy(root, ctx).

   Layout rule this file implements:
     · desktop: one block list (inline editing) + one sticky preview.
     · phone:   Edit / Preview tabs, one pane at a time, scroll kept per tab.
     · blocks start collapsed, with a one-line summary.
     · every block can be moved up/down; nested blocks move inside their parent.

   THE SHADOW ROOT: the shell markup (<template id="nero-editor-shell">) and
   dashboard/static/css/nero-editor.css are rendered inside a shadow root.
   That containment is deliberate — the editor ships its own tokens and
   element rules (`*`, `h1`, `.btn`, `.field`), and a preview must not
   restyle the dashboard it is being previewed in. Every query below goes
   through `root` (the shadow root), never `document`.

   Drafts live in IndexedDB per (guild, format) through editor-draft.js.
   Everything else goes through the dashboard's own routes: roles/channels/
   emojis, templates and Action Sets, upload-limit, and Send. Send posts a
   Classic message to /api/embedbuilder/send; Components V2 is not sent yet
   (sendBlocker() below says so).
   ═══════════════════════════════════════════════════════════════ */
(function () {
    'use strict';

    const D = window.NeroDoc;
    const L = window.NeroLegacy;
    const NP = window.NeroPanel;
    const P = window.NeroPreview;

    const SAVE_DELAY = 700;
    const CONTEXT_TIMEOUT = 8000; // boot must not wait forever on Discord lookups
    const API = '/api/embedbuilder';
    const HISTORY_LIMIT = 60;
    const HISTORY_COALESCE_MS = 900;
    const MAX_ATTACHMENTS = 10;

    // The one Add menu, grouped. Every type the old page could add is here;
    // V2-only layout blocks appear only in V2 mode.
    const ADD_GROUPS = [
        { title: 'Content', types: ['text', 'embed', 'attachments'] },
        { title: 'Interactive', types: ['role_buttons', 'role_select', 'action_menu'] },
        { title: 'Layout', types: ['container', 'section', 'media', 'separator', 'collapsible'], v2: true },
    ];

    const MENUS = { 'add-menu': 'add-btn', 'more-menu': 'more-btn', 'developer-panel': 'dev-btn' };

    const FORMATS = {
        bold: ['**', '**'],
        italic: ['*', '*'],
        underline: ['__', '__'],
        strike: ['~~', '~~'],
        code: ['`', '`'],
        spoiler: ['||', '||'],
        quote: ['> ', ''],
    };

    // A deliberately small unicode set: the picker's job is to keep the
    // keyboard out of the way, and the searchable guild/app lists carry the
    // custom emoji. Every entry inserts its real character.
    const UNICODE_EMOJI = [
        ['😀', 'grin smile happy'], ['😄', 'smile happy'], ['😉', 'wink'], ['😍', 'love heart eyes'],
        ['😎', 'cool sunglasses'], ['🤔', 'think'], ['😅', 'sweat'], ['😭', 'cry sad'],
        ['😡', 'angry mad'], ['🥳', 'party celebrate'], ['👋', 'wave hello'], ['👍', 'thumbs up yes'],
        ['👎', 'thumbs down no'], ['🙏', 'thanks pray'], ['👏', 'clap'], ['💪', 'strong'],
        ['🔥', 'fire hot'], ['✨', 'sparkles'], ['⭐', 'star'], ['🎉', 'party tada'],
        ['🎮', 'game controller'], ['🎵', 'music note'], ['🎨', 'art paint'], ['📢', 'announce megaphone'],
        ['📌', 'pin'], ['📝', 'note write'], ['✅', 'check done'], ['❌', 'cross no'],
        ['⚠️', 'warning'], ['❓', 'question'], ['❤️', 'heart love'], ['💜', 'purple heart'],
        ['💎', 'gem diamond'], ['🌸', 'flower pink'], ['🍀', 'clover luck'], ['🌙', 'moon night'],
        ['☀️', 'sun day'], ['⚡', 'bolt fast'], ['🏆', 'trophy win'], ['🎁', 'gift'],
        ['🛡️', 'shield mod'], ['🔒', 'lock private'], ['🔓', 'unlock'], ['⏰', 'clock time'],
        ['📅', 'calendar date'], ['💬', 'chat message'], ['📣', 'announce'], ['🧠', 'brain'],
    ];
    // Classic's standard emoji table, searchable by its category names.
    [
        ['smileys', '😀 😁 😂 🤣 😊 😇 🙂 🙃 😉 😌 😍 🥰 😘 😗 😋 😛 😜 🤪 🤑 🤗 🤔 🤨 😐 😑 😶 🙄 😏 😣 😥 😮 🤐 😯 😪 😫 🥱 😴 🤤 😒 😓 😔 😕 🫠 🥲 😢 😭 😤 😠 😡 🤬 🤯 😳 🥵 🥶 😱 😨 😰'],
        ['people', '👋 🤚 🖐️ ✋ 🖖 👌 🤌 🤏 ✌️ 🤞 🫰 🤟 🤘 🤙 👈 👉 👆 👇 ☝️ 👍 👎 ✊ 👊 🤛 🤜 👏 🙌 🫶 👐 🤲 🙏 💪 🦾 🫵 🧠 👀 👁️ 👶 🧒 👦 👧 🧑 👨 👩 🧓 👴 👵'],
        ['animals', '🐶 🐱 🐭 🐹 🐰 🦊 🐻 🐼 🐨 🐯 🦁 🐮 🐷 🐸 🐵 🙈 🙉 🙊 🐔 🐧 🐦 🐤 🦆 🦅 🦉 🦇 🦺 🐺 🐗 🐴 🦄 🐝 🐛 🦋 🐌 🐞 🐢 🐍 🦎 🦖 🐙 🐳 🐬 🐟 🐠'],
        ['food', '🍏 🍎 🍐 🍊 🍋 🍌 🍉 🍇 🍓 🫐 🍈 🍒 🍑 🥭 🍍 🥥 🥝 🍅 🍆 🥑 🥦 🌽 🥕 🥐 🍞 🥖 🧀 🍗 🍔 🍟 🍕 🌭 🥪 🌮 🌯 🍜 🍣 🍱 🍰 🎂 🍩 🍪 🍫 🍿 🍵 ☕'],
        ['objects', '⌚ 📱 💻 ⌨️ 🖥️ 🖨️ 📷 🎥 📞 📺 🎮 🕹️ 💡 🔦 📔 📚 📝 ✏️ 🖊️ 📌 📎 ✂️ 🔒 🔑 🔨 🧰 ⚙️ 🧲 🎁 🎈 🎉 🎊 🏆 🥇 🎖️'],
        ['symbols', '❤️ 🧡 💛 💚 💙 💜 🖤 🤍 🤎 💔 ❣️ 💕 💞 💓 💗 💖 💘 ✨ ⭐ 🌟 💫 ⚡ 🔥 💥 💯 ✅ ❌ ❗ ❓ 💤 🔔 🔕 🚫 ⚠️ ♻️ 🆗 🆕 🆒 🔞'],
        ['flags', '🏁 🚩 🎌 🏴 🏳️ 🏳️‍🌈'],
    ].forEach(([category, list]) => list.split(' ').forEach(emoji => {
        const known = UNICODE_EMOJI.find(entry => entry[0] === emoji);
        if (known) known[1] += ' ' + category;
        else UNICODE_EMOJI.push([emoji, category]);
    }));

    let host = null;               // light-DOM element carrying data-page-module
    let root = null;               // shadow root that contains the editor
    let bound = [];                // [target, type, handler, opts] for teardown
    let toastTimer = null;

    const $ = id => (root ? root.getElementById(id) : null);

    function listen(target, type, handler, opts) {
        if (!target || !target.addEventListener) return handler;
        target.addEventListener(type, handler, opts);
        bound.push([target, type, handler, opts]);
        return handler;
    }

    const state = {
        guildId: null,
        lockedGuild: false,
        format: 'classic',
        doc: null,
        assets: new Map(),          // assetId -> Blob
        urls: new Map(),            // assetId -> object URL
        open: new Set(),            // expanded block ids
        mobileTab: 'edit',
        scroll: { edit: 0, preview: 0 },
        issues: [],
        payload: null,
        save: { status: 'loading', error: null, at: null },
        saveTimer: null,
        saveSeq: 0,
        booted: false,
        history: { past: [], future: [], lastKey: null, lastAt: 0 },
        limits: {
            fileBytesMax: 20 * 1024 * 1024,
            totalBytesMax: 100 * 1024 * 1024,
            verified: false,
        },
        focused: null,
        caret: null,               // {el, start, end} — survives a picker stealing focus
        writing: false,
        templates: [],
        // The named template this message is saved as. The snapshot is the
        // serialized document at the moment of the last successful save, so
        // "unsaved changes" is a comparison, not a guess.
        template: {
            name: '', snapshot: '', at: null,
            shape: 'wrapped',   // how the row was stored: a bare embed or a whole document
            blocked: false,     // the loaded row cannot be written back exactly
            kept: 0,            // values with no input, kept untouched
        },
        saveDialog: { mode: 'name' },
        draftName: '',
        draftList: [],
        contextProblem: null,   // roles/channels could not be read
        jsonTab: 'import',
        actionSets: [],            // server-side manager rows
        asEditing: null,
        asDraft: { name: '', actions: [] },
        asError: null,             // why the last Action Sets read failed
        templatesError: null,
        net: { online: true },     // navigator.onLine, kept live
        conflict: null,            // {tabId, at, hash} from another tab
        restorable: null,          // {label, at} of the one kept copy
        templateBackup: null,      // {name, at} of the row kept before the last overwrite
        restoreBusy: false,
        revealed: new Set(),       // spoiler keys the reader has opened
    };

    function resetState() {
        state.guildId = null;
        state.lockedGuild = false;
        state.format = 'classic';
        state.doc = null;
        state.assets = new Map();
        state.urls = new Map();
        state.open = new Set();
        state.mobileTab = 'edit';
        state.scroll = { edit: 0, preview: 0 };
        state.issues = [];
        state.payload = null;
        state.save = { status: 'loading', error: null, at: null };
        state.saveTimer = null;
        state.saveSeq = 0;
        state.booted = false;
        state.history = { past: [], future: [], lastKey: null, lastAt: 0 };
        state.limits = {
            fileBytesMax: 20 * 1024 * 1024,
            totalBytesMax: 100 * 1024 * 1024,
            verified: false,
        };
        state.focused = null;
        state.caret = null;
        state.writing = false;
        state.templates = [];
        state.template = { name: '', snapshot: '', at: null, shape: 'wrapped', blocked: false, kept: 0 };
        state.saveDialog = { mode: 'name' };
        state.draftName = '';
        state.draftList = [];
        state.jsonTab = 'import';
        state.actionSets = [];
        state.asEditing = null;
        state.asDraft = { name: '', actions: [] };
        state.asError = null;
        state.templatesError = null;
        state.net = { online: navigator.onLine !== false };
        state.conflict = null;
        state.restorable = null;
        state.templateBackup = null;
        state.restoreBusy = false;
        state.revealed = new Set();
    }

    // ── small helpers ────────────────────────────────────────────
    function h(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function getPath(obj, path) {
        let current = obj;
        for (let i = 0; i < path.length; i += 1) {
            if (current == null) return undefined;
            current = current[path[i]];
        }
        return current;
    }

    function setPath(obj, path, value) {
        let current = obj;
        for (let i = 0; i < path.length - 1; i += 1) {
            if (current[path[i]] == null) current[path[i]] = {};
            current = current[path[i]];
        }
        current[path[path.length - 1]] = value;
    }

    function findBlock(id, list, parent) {
        list = list || state.doc.blocks;
        parent = parent || null;
        for (let i = 0; i < list.length; i += 1) {
            if (list[i].id === id) return { block: list[i], list: list, index: i, parent: parent };
            const kids = list[i].children;
            if (kids && kids.length) {
                const found = findBlock(id, kids, list[i]);
                if (found) return found;
            }
        }
        return null;
    }

    function walkBlocks(list, fn, depth) {
        depth = depth || 0;
        list.forEach(block => {
            fn(block, depth);
            if (block.children && block.children.length) walkBlocks(block.children, fn, depth + 1);
        });
    }

    function icon(name) {
        const paths = {
            up: 'M12 19V5M5 12l7-7 7 7',
            down: 'M12 5v14M19 12l-7 7-7-7',
            trash: 'M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13',
            add: 'M12 5v14M5 12h14',
            file: 'M7 3h7l4 4v14H7z',
            copy: 'M9 9h10v11H9zM5 15V5h10',
            chevron: 'M9 6l6 6-6 6',
        };
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        svg.setAttribute('viewBox', '0 0 24 24');
        svg.setAttribute('aria-hidden', 'true');
        svg.setAttribute('class', 'ico');
        const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        path.setAttribute('d', paths[name] || '');
        path.setAttribute('fill', 'none');
        path.setAttribute('stroke', 'currentColor');
        path.setAttribute('stroke-width', '2');
        path.setAttribute('stroke-linecap', 'round');
        path.setAttribute('stroke-linejoin', 'round');
        svg.appendChild(path);
        return svg;
    }

    function actionButton(label, attrs, className) {
        const button = h('button', 'icon-btn ' + (className || ''));
        button.type = 'button';
        Object.keys(attrs).forEach(key => {
            if (key === 'action') button.dataset.action = attrs[key];
            else if (key === 'icon') button.appendChild(icon(attrs[key]));
            else button.dataset[key] = String(attrs[key]);
        });
        if (label) {
            button.setAttribute('aria-label', label);
            button.title = label;
        }
        return button;
    }

    function field(labelText, control, hint) {
        const wrap = h('div', 'field');
        wrap.appendChild(h('span', 'field-label', labelText));
        if (control.matches && control.matches('input, select, textarea') && !control.getAttribute('aria-label')) {
            control.setAttribute('aria-label', labelText);
        }
        wrap.appendChild(control);
        if (hint) wrap.appendChild(h('span', 'field-hint', hint));
        return wrap;
    }

    function bindPath(node, block, path, kind) {
        node.dataset.id = block.id;
        node.dataset.path = JSON.stringify(path);
        node.dataset.kind = kind || 'text';
        return node;
    }

    function textInput(block, path, opts) {
        opts = opts || {};
        const input = h('input', 'input');
        input.type = opts.type || 'text';
        input.value = getPath(block, path) == null ? '' : getPath(block, path);
        if (opts.placeholder) input.placeholder = opts.placeholder;
        if (opts.maxlength) input.maxLength = opts.maxlength;
        if (opts.min !== undefined) input.min = opts.min;
        if (opts.max !== undefined) input.max = opts.max;
        return bindPath(input, block, path, opts.type === 'number' ? 'number' : (opts.type === 'color' ? 'color' : 'text'));
    }

    function textArea(block, path, opts) {
        opts = opts || {};
        const area = h('textarea', 'input');
        area.rows = opts.rows || 3;
        area.value = getPath(block, path) == null ? '' : getPath(block, path);
        if (opts.placeholder) area.placeholder = opts.placeholder;
        if (opts.maxlength) area.maxLength = opts.maxlength;
        return bindPath(area, block, path, 'text');
    }

    function selectInput(block, path, options) {
        const select = h('select', 'input');
        options.forEach(option => {
            const node = h('option', null, option.label);
            node.value = option.value;
            select.appendChild(node);
        });
        const current = getPath(block, path);
        select.value = current == null ? '' : String(current);
        return bindPath(select, block, path, 'select');
    }

    function checkInput(block, path, labelText) {
        const wrap = h('label', 'checkbox');
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.checked = !!getPath(block, path);
        bindPath(input, block, path, 'checkbox');
        wrap.appendChild(input);
        wrap.appendChild(h('span', null, labelText));
        return wrap;
    }

    function roleOptions(guildId, includeNone) {
        const roles = D.guildById(guildId).roles.map(r => ({ value: r.id, label: r.name }));
        if (includeNone) roles.unshift({ value: '', label: 'No requirement' });
        if (!roles.length) {
            roles.push({ value: '', label: state.contextProblem ? 'Roles could not be read' : 'No roles yet' });
        }
        return roles;
    }

    function itemToggle(label, block, path, index) {
        const button = h('button', 'item-title');
        button.type = 'button';
        button.dataset.action = 'toggle-item';
        button.dataset.id = block.id;
        button.dataset.arr = JSON.stringify(path);
        button.dataset.index = index;
        button.appendChild(h('span', 'caret', '▾'));
        const text = h('span', 'item-title-text', label);
        text.setAttribute('dir', 'auto');
        text.title = label;
        button.title = label;
        button.appendChild(text);
        return button;
    }

    function itemTools(block, path, index) {
        const wrap = h('div', 'item-tools');
        wrap.appendChild(actionButton('Move up', { action: 'move-item', id: block.id, arr: JSON.stringify(path), index: index, dir: '-1', icon: 'up' }));
        wrap.appendChild(actionButton('Move down', { action: 'move-item', id: block.id, arr: JSON.stringify(path), index: index, dir: '1', icon: 'down' }));
        wrap.appendChild(actionButton('Duplicate', { action: 'duplicate-item', id: block.id, arr: JSON.stringify(path), index: index, icon: 'copy' }));
        wrap.appendChild(actionButton('Remove', { action: 'remove-item', id: block.id, arr: JSON.stringify(path), index: index, icon: 'trash' }, 'danger'));
        return wrap;
    }

    // Restrictions are three optional fields that used to sit in the middle
    // of every button row. They are still here, under one summary, with a
    // count so a collapsed button still says it is restricted.
    function restrictionsBox(block, path, items) {
        const details = h('details', 'restrictions');
        const summary = h('summary');
        summary.appendChild(h('span', 'caret', '▸'));
        summary.appendChild(h('span', null, 'Restrictions'));
        const badge = h('span', 'restrictions-badge');
        summary.appendChild(badge);
        details.appendChild(summary);
        const grid = h('div', 'restriction-grid');
        items.forEach(node => grid.appendChild(node));
        details.appendChild(grid);
        details.addEventListener('toggle', () => {
            const caret = summary.querySelector('.caret');
            if (caret) caret.textContent = details.open ? '▾' : '▸';
        });
        const update = () => {
            const count = getPath(block, path.concat(['requiredRoleId'])) ? 1 : 0;
            const expiry = Number(getPath(block, path.concat(['expiryDays'])) || 0);
            const booster = !!getPath(block, path.concat(['boosterOnly']));
            const total = count + (expiry ? 1 : 0) + (booster ? 1 : 0);
            badge.textContent = total ? String(total) : '';
            badge.hidden = !total;
            summary.classList.toggle('has-restrictions', !!total);
            badge.dataset.count = String(total);
            details.dataset.restrictions = String(total);
        };
        update();
        details.updateRestrictions = update;
        return details;
    }

    function addButton(label, block, path, factory) {
        const button = h('button', 'btn add-btn');
        button.type = 'button';
        button.dataset.action = 'add-item';
        button.dataset.id = block.id;
        button.dataset.arr = JSON.stringify(path);
        button.dataset.factory = factory;
        button.appendChild(icon('add'));
        button.appendChild(h('span', null, label));
        return button;
    }

    // ── block bodies ─────────────────────────────────────────────
    const FACTORIES = {
        field: D.makeField,
        button: D.makeButton,
        roleOption: D.makeSelectOption,
        menuOption: D.makeMenuOption,
        mediaItem: () => ({ id: D.uid('media'), url: '', description: '' }),
        textChild: () => D.makeBlock('text', { text: '' }),
        actionSet: D.makeActionSet,
        action: () => ({ type: 'send_message', message: '', public: false, allowRoleMentions: false }),
    };

    function bodyText(block, depth) {
        const wrap = h('div', 'stack');
        const area = textArea(block, ['text'], { rows: 4, placeholder: 'Write what members will read…' });
        wrap.appendChild(area);
        wrap.appendChild(counterHint(block, () => (block.text || '').length,
            state.format === 'v2' ? D.LIMITS.v2.textDisplay : D.LIMITS.classic.content));
        return wrap;
    }

    function counterHint(block, getCount, max) {
        const hint = h('p', 'counter');
        hint.dataset.counterFor = block.id;
        const update = () => {
            const count = getCount();
            hint.textContent = count + ' / ' + max;
            hint.classList.toggle('over', count > max);
        };
        update();
        hint.updateCount = update;
        return hint;
    }

    function bodyEmbed(block) {
        const wrap = h('div', 'stack');
        const grid = h('div', 'grid two');
        grid.appendChild(field('Title', textInput(block, ['title'], { maxlength: 256 })));
        grid.appendChild(field('Title URL', textInput(block, ['titleUrl'], {
            placeholder: 'https://… (makes the title a link)',
        })));
        const colorRow = h('div', 'inline-row');
        colorRow.appendChild(textInput(block, ['color'], { type: 'color' })).setAttribute('aria-label', 'Colour picker');
        colorRow.appendChild(textInput(block, ['color'], { placeholder: '#7c5cbf' }));
        grid.appendChild(field('Colour', colorRow));
        grid.appendChild(field('Author', textInput(block, ['author'], { placeholder: 'Who wrote it' })));
        grid.appendChild(field('Author icon URL', textInput(block, ['authorIcon'], { placeholder: 'https://…' })));
        grid.appendChild(field('Author URL', textInput(block, ['authorUrl'], {
            placeholder: 'https://… (makes the author a link)',
        })));
        grid.appendChild(field('Timestamp', textInput(block, ['timestamp'], {
            placeholder: '2026-02-11T09:30:00Z', maxlength: 40,
        })));
        grid.appendChild(field('Footer text', textInput(block, ['footer'], { placeholder: 'Small print' })));
        grid.appendChild(field('Footer icon URL', textInput(block, ['footerIcon'], { placeholder: 'https://…' })));
        grid.appendChild(field('Image URL', textInput(block, ['image'], { placeholder: 'https://… or attachment://file.png' })));
        grid.appendChild(field('Thumbnail URL', textInput(block, ['thumbnail'], { placeholder: 'https://…' })));
        wrap.appendChild(grid);
        wrap.appendChild(field('Description', textArea(block, ['description'], { rows: 4, maxlength: 4096 })));

        const fieldsBox = h('div', 'items');
        fieldsBox.appendChild(h('h4', 'items-title', 'Fields'));
        (block.fields || []).forEach((item, index) => {
            const row = h('div', 'item');
            const gridRow = h('div', 'grid two');
            gridRow.appendChild(field('Name', textInput(block, ['fields', index, 'name'], { maxlength: 256 })));
            gridRow.appendChild(field('Value', textInput(block, ['fields', index, 'value'], { maxlength: 1024 })));
            row.appendChild(gridRow);
            const foot = h('div', 'item-foot');
            foot.appendChild(checkInput(block, ['fields', index, 'inline'], 'Inline'));
            foot.appendChild(itemTools(block, ['fields'], index));
            row.appendChild(foot);
            fieldsBox.appendChild(row);
        });
        fieldsBox.appendChild(addButton('Add field', block, ['fields'], 'field'));
        wrap.appendChild(fieldsBox);
        return wrap;
    }

    function bodyAttachments(block) {
        const wrap = h('div', 'stack');
        const input = document.createElement('input');
        input.type = 'file';
        input.setAttribute('aria-label', 'Add attachment files');
        input.multiple = true;
        input.id = 'file-' + block.id;
        input.className = 'visually-hidden';
        input.dataset.fileInputFor = block.id;
        wrap.appendChild(input);

        const pick = actionButton('Choose files', { action: 'pick-files', id: block.id, icon: 'file' }, 'add-btn secondary');
        pick.textContent = '';
        pick.appendChild(icon('file'));
        pick.appendChild(h('span', null, 'Choose files'));
        wrap.appendChild(pick);
        wrap.appendChild(h('p', 'hint', 'or drop files here'));
        wrap.addEventListener('dragover', event => {
            if (Array.from(event.dataTransfer.types).indexOf('Files') !== -1) event.preventDefault();
        });
        wrap.addEventListener('drop', event => {
            if (!event.dataTransfer.files.length) return;
            event.preventDefault();
            addFiles(block.id, event.dataTransfer.files);
        });

        const usage = h('p', 'counter');
        usage.dataset.attachUsage = block.id;
        usage.textContent = usageText();
        wrap.appendChild(usage);

        const list = h('div', 'items');
        (block.files || []).forEach((file, index) => {
            const row = h('div', 'item file-item');
            const name = h('div', 'file-name');
            name.appendChild(h('strong', null, file.name));
            name.appendChild(h('span', 'hint', formatBytes(file.size) + ' · ' + (file.mime || 'unknown type')));
            row.appendChild(name);
            row.appendChild(itemTools(block, ['files'], index));
            list.appendChild(row);
        });
        if (!block.files.length) list.appendChild(h('p', 'hint', 'No files yet.'));
        wrap.appendChild(list);
        return wrap;
    }

    function bodyRoleButtons(block) {
        const wrap = h('div', 'stack');
        const panel = h('div', 'grid two panel-grid');
        panel.appendChild(field('Panel mode', selectInput(block, ['panel', 'exclusive'], [
            { value: 0, label: 'Normal' },
            { value: 1, label: 'Exclusive' },
        ])));
        panel.appendChild(field('Max roles', textInput(block, ['panel', 'maxRoles'], { type: 'number', min: 0, max: 25 })));
        wrap.appendChild(panel);
        // The wording is the owner's, word for word: this is the one setting
        // that changes what the bot does to a member's roles, so it says so in
        // full instead of "confirm?", on its own full-width row that does not
        // wrap mid-sentence in a phone column.
        const confirmRow = h('div', 'field field-check');
        confirmRow.appendChild(checkInput(block, ['panel', 'requireConfirmation'],
            'Require confirmation before giving or removing roles'));
        confirmRow.appendChild(h('span', 'field-hint',
            'The member taps again to confirm, and the bot changes nothing until they do.'));
        wrap.appendChild(confirmRow);

        const items = h('div', 'items');
        items.appendChild(h('h4', 'items-title', 'Buttons'));
        (block.buttons || []).forEach((button, index) => {
            const item = h('div', 'item');
            item.appendChild(itemToggle('Button ' + (index + 1) + (button.label ? ' · ' + button.label : ''), block, ['buttons'], index));
            const body = h('div', 'item-body');
            const kind = D.buttonKind(button);
            item.dataset.does = kind;
            const grid = h('div', 'grid two');
            const doesSelect = selectInput(block, ['buttons', index, 'does'], [
                { value: 'role', label: 'Gives a role' },
                { value: 'link', label: 'Opens a link' },
                { value: 'action', label: 'Runs an Action Set' },
            ]);
            doesSelect.id = 'does-' + button.id;
            grid.appendChild(field('Button does', doesSelect));
            grid.appendChild(field('Label', textInput(block, ['buttons', index, 'label'], { maxlength: 80 })));
            grid.appendChild(field('Emoji', textInput(block, ['buttons', index, 'emoji'], { placeholder: '🎮 or <:name:id>' })));
            body.appendChild(grid);

            // Only the chosen behaviour's fields are shown. What the other
            // choices hold stays on the button, and the line below says so.
            const choice = h('div', 'does-fields does-' + kind);
            const colour = selectInput(block, ['buttons', index, 'style'], [
                { value: 'primary', label: 'Blurple' },
                { value: 'secondary', label: 'Grey' },
                { value: 'success', label: 'Green' },
                { value: 'danger', label: 'Red' },
            ]);
            if (kind === 'role') {
                const roleSelect = selectInput(block, ['buttons', index, 'roleId'], roleOptions(state.guildId, false));
                roleSelect.id = 'role-' + button.id;
                choice.appendChild(field('Role', roleSelect));
                choice.appendChild(field('Style', colour));
                choice.appendChild(restrictionsBox(block, ['buttons', index], [
                    field('Required role', selectInput(block, ['buttons', index, 'requiredRoleId'], roleOptions(state.guildId, true))),
                    field('Expiry (days)', textInput(block, ['buttons', index, 'expiryDays'], { type: 'number', min: 0, max: 365 })),
                    checkInput(block, ['buttons', index, 'boosterOnly'], 'Boosters only'),
                ]));
            } else if (kind === 'link') {
                const urlInput = textInput(block, ['buttons', index, 'url'], { placeholder: 'https://…', maxlength: 512 });
                urlInput.id = 'url-' + button.id;
                choice.appendChild(field('Link URL', urlInput));
                choice.appendChild(h('p', 'hint', 'Link buttons are grey in Discord and the URL is the whole behaviour.'));
            } else {
                const sets = (state.doc.actionSets || []).map(set => ({ value: set.id, label: set.name || 'Untitled set' }));
                const picker = selectInput(block, ['buttons', index, 'actionSetId'],
                    [{ value: '', label: 'Pick an Action Set' }].concat(sets));
                picker.id = 'actset-' + button.id;
                choice.appendChild(field('Action Set', picker));
                choice.appendChild(field('Style', colour));
                choice.appendChild(h('p', 'hint', sets.length
                    ? 'Action buttons are saved here; sending them arrives with the send stage.'
                    : 'No Action Sets on this server yet — create one under Action Sets…'));
            }
            body.appendChild(choice);

            const kept = [];
            if (kind !== 'role' && button.roleId) kept.push('role ' + (button.roleName || roleName(button.roleId)));
            if (kind !== 'link' && button.url) kept.push('the link URL');
            if (kind !== 'action' && button.actionSetId) kept.push('the Action Set');
            if (kept.length) {
                const note = h('p', 'hint does-kept', 'Kept for switching back: ' + kept.join(' · '));
                note.dataset.kept = 'yes';
                body.appendChild(note);
            }
            item.appendChild(body);
            const foot = h('div', 'item-foot');
            foot.appendChild(itemTools(block, ['buttons'], index));
            item.appendChild(foot);
            items.appendChild(item);
        });
        items.appendChild(addButton('Add button', block, ['buttons'], 'button'));
        wrap.appendChild(items);
        return wrap;
    }

    function bodyRoleSelect(block) {
        const wrap = h('div', 'stack');
        const head = h('div', 'grid two');
        head.appendChild(field('Placeholder', textInput(block, ['placeholder'], { maxlength: 150 })));
        const range = h('div', 'inline-row');
        range.appendChild(textInput(block, ['minValues'], { type: 'number', min: 0, max: 25 })).setAttribute('aria-label', 'Minimum choices');
        range.appendChild(textInput(block, ['maxValues'], { type: 'number', min: 0, max: 25 })).setAttribute('aria-label', 'Maximum choices');
        head.appendChild(field('Min / max choices', range));
        wrap.appendChild(head);
        const items = h('div', 'items');
        items.appendChild(h('h4', 'items-title', 'Options'));
        (block.options || []).forEach((option, index) => {
            const item = h('div', 'item');
            const grid = h('div', 'grid two');
            grid.appendChild(field('Label', textInput(block, ['options', index, 'label'], { maxlength: 100 })));
            grid.appendChild(field('Role', selectInput(block, ['options', index, 'roleId'], roleOptions(state.guildId, false))));
            grid.appendChild(field('Description', textInput(block, ['options', index, 'description'], { maxlength: 100 })));
            grid.appendChild(field('Emoji', textInput(block, ['options', index, 'emoji'])));
            item.appendChild(grid);
            item.appendChild(restrictionsBox(block, ['options', index], [
                field('Required role', selectInput(block, ['options', index, 'requiredRoleId'], roleOptions(state.guildId, true))),
                field('Expiry (days)', textInput(block, ['options', index, 'expiryDays'], { type: 'number', min: 0, max: 365 })),
                checkInput(block, ['options', index, 'boosterOnly'], 'Boosters only'),
            ]));
            const foot = h('div', 'item-foot');
            foot.appendChild(itemTools(block, ['options'], index));
            item.appendChild(foot);
            items.appendChild(item);
        });
        items.appendChild(addButton('Add option', block, ['options'], 'roleOption'));
        wrap.appendChild(items);
        return wrap;
    }

    function bodyActionMenu(block) {
        const wrap = h('div', 'stack');
        const head = h('div', 'grid two');
        head.appendChild(field('Placeholder', textInput(block, ['placeholder'], { maxlength: 150 })));
        const range = h('div', 'inline-row');
        range.appendChild(textInput(block, ['minValues'], { type: 'number', min: 0, max: 25 })).setAttribute('aria-label', 'Minimum choices');
        range.appendChild(textInput(block, ['maxValues'], { type: 'number', min: 0, max: 25 })).setAttribute('aria-label', 'Maximum choices');
        head.appendChild(field('Min / max choices', range));
        wrap.appendChild(head);

        const items = h('div', 'items');
        items.appendChild(h('h4', 'items-title', 'Options'));
        const setOptions = (state.doc.actionSets || []).map(set => ({ value: set.id, label: set.name || 'Untitled set' }));
        setOptions.unshift({ value: '', label: 'Pick an Action Set' });
        (block.options || []).forEach((option, index) => {
            const item = h('div', 'item');
            const grid = h('div', 'grid two');
            grid.appendChild(field('Label', textInput(block, ['options', index, 'label'], { maxlength: 100 })));
            grid.appendChild(field('Action Set', selectInput(block, ['options', index, 'actionSetId'], setOptions)));
            grid.appendChild(field('Description', textInput(block, ['options', index, 'description'], { maxlength: 100 })));
            grid.appendChild(field('Emoji', textInput(block, ['options', index, 'emoji'])));
            item.appendChild(grid);
            const foot = h('div', 'item-foot');
            foot.appendChild(field('Value', textInput(block, ['options', index, 'value'], { placeholder: 'auto from label' })));
            foot.appendChild(itemTools(block, ['options'], index));
            item.appendChild(foot);
            items.appendChild(item);
        });
        items.appendChild(addButton('Add option', block, ['options'], 'menuOption'));
        wrap.appendChild(items);

        const sets = h('div', 'items');
        sets.appendChild(h('h4', 'items-title', 'Action Sets used by this block'));
        (state.doc.actionSets || []).forEach((set, setIndex) => {
            const item = h('div', 'item');
            // Action Sets live on the document, not on the block, so these
            // controls carry the owning block id only for re-rendering.
            const nameInput = h('input', 'input');
            nameInput.value = set.name || '';
            nameInput.setAttribute('aria-label', 'Action Set name');
            nameInput.dataset.id = block.id;
            nameInput.dataset.path = JSON.stringify(['actionSets', setIndex, 'name']);
            nameInput.dataset.kind = 'doc';
            item.appendChild(field('Set name', nameInput));
            (set.actions || []).forEach((action, actionIndex) => {
                const actionBox = h('div', 'subitem');
                actionBox.appendChild(h('span', 'badge soft', action.type));
                const message = h('textarea', 'input');
                message.rows = 2;
                message.value = action.message || '';
                message.dataset.id = block.id;
                message.dataset.kind = 'doc';
                message.dataset.path = JSON.stringify(['actionSets', setIndex, 'actions', actionIndex, 'message']);
                actionBox.appendChild(field('Message', message));
                const flags = h('div', 'inline-row');
                flags.appendChild(docCheck(block, ['actionSets', setIndex, 'actions', actionIndex, 'public'], 'Public reply'));
                flags.appendChild(docCheck(block, ['actionSets', setIndex, 'actions', actionIndex, 'allowRoleMentions'], 'Allow role mentions'));
                actionBox.appendChild(flags);
                const tools = h('div', 'item-foot');
                tools.appendChild(actionButton('Remove action', {
                    action: 'remove-doc-item', id: block.id,
                    arr: JSON.stringify(['actionSets', setIndex, 'actions']), index: actionIndex, icon: 'trash',
                }, 'danger'));
                actionBox.appendChild(tools);
                item.appendChild(actionBox);
            });
            const tools = h('div', 'item-foot');
            tools.appendChild(actionButton('Add action', {
                action: 'add-doc-item', id: block.id,
                arr: JSON.stringify(['actionSets', setIndex, 'actions']), factory: 'action', icon: 'add',
            }, 'add-btn'));
            tools.appendChild(actionButton('Delete set', {
                action: 'remove-doc-item', id: block.id, arr: JSON.stringify(['actionSets']), index: setIndex, icon: 'trash',
            }, 'danger'));
            item.appendChild(tools);
            sets.appendChild(item);
        });
        sets.appendChild(actionButton('Add Action Set', { action: 'add-doc-item', id: block.id, arr: JSON.stringify(['actionSets']), factory: 'actionSet', icon: 'add' }, 'add-btn'));
        const guildRow = h('div', 'inline-row');
        guildRow.appendChild(actionButton('Attach server Action Sets', { action: 'attach-guild-sets', id: block.id, icon: 'file' }, 'add-btn secondary'));
        sets.appendChild(guildRow);
        wrap.appendChild(sets);
        return wrap;
    }

    function docCheck(block, path, labelText) {
        const wrap = h('label', 'checkbox');
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.checked = !!getPath(state.doc, path);
        input.dataset.id = block.id;
        input.dataset.kind = 'checkbox-doc';
        input.dataset.path = JSON.stringify(path);
        wrap.appendChild(input);
        wrap.appendChild(h('span', null, labelText));
        return wrap;
    }

    function bodyContainer(block, depth) {
        const wrap = h('div', 'stack');
        const row = h('div', 'grid two');
        const colorRow = h('div', 'inline-row');
        colorRow.appendChild(textInput(block, ['accentColor'], { type: 'color' })).setAttribute('aria-label', 'Colour picker');
        colorRow.appendChild(textInput(block, ['accentColor'], { placeholder: '#5865F2' }));
        row.appendChild(field('Accent colour', colorRow));
        row.appendChild(field('Spoiler', checkInput(block, ['spoiler'], 'Hide until clicked')));
        wrap.appendChild(row);
        wrap.appendChild(childrenBox(block, depth));
        return wrap;
    }

    function bodySection(block) {
        const wrap = h('div', 'stack');
        const texts = h('div', 'items');
        texts.appendChild(h('h4', 'items-title', 'Text (up to 3)'));
        (block.children || []).forEach((child, index) => {
            const item = h('div', 'item');
            const area = h('textarea', 'input');
            area.rows = 2;
            area.value = child.text || '';
            area.placeholder = 'Section text…';
            area.setAttribute('aria-label', 'Section text ' + (index + 1));
            area.dataset.id = block.id;
            area.dataset.path = JSON.stringify(['children', index, 'text']);
            area.dataset.kind = 'text';
            item.appendChild(area);
            item.appendChild(itemTools(block, ['children'], index));
            texts.appendChild(item);
        });
        if ((block.children || []).length < 3) {
            texts.appendChild(actionButton('Add text', { action: 'add-item', id: block.id, arr: JSON.stringify(['children']), factory: 'textChild', icon: 'add' }, 'add-btn'));
        }
        wrap.appendChild(texts);

        const accessory = h('div', 'grid two');
        accessory.appendChild(field('Accessory', selectInput(block, ['accessory', 'kind'], [
            { value: 'none', label: 'None' },
            { value: 'thumbnail', label: 'Thumbnail' },
            { value: 'button', label: 'Button' },
        ])));
        if (block.accessory.kind === 'thumbnail') {
            accessory.appendChild(field('Thumbnail URL', textInput(block, ['accessory', 'url'], { placeholder: 'https://…' })));
        } else if (block.accessory.kind === 'button') {
            accessory.appendChild(field('Button label', textInput(block, ['accessory', 'label'], { maxlength: 80 })));
            accessory.appendChild(field('Button style', selectInput(block, ['accessory', 'style'], [
                { value: 'primary', label: 'Blurple' },
                { value: 'secondary', label: 'Grey' },
                { value: 'success', label: 'Green' },
                { value: 'danger', label: 'Red' },
            ])));
        }
        wrap.appendChild(accessory);
        return wrap;
    }

    function bodyMedia(block) {
        const wrap = h('div', 'stack');
        const items = h('div', 'items');
        items.appendChild(h('h4', 'items-title', 'Items'));
        (block.items || []).forEach((item, index) => {
            const row = h('div', 'item');
            const grid = h('div', 'grid two');
            grid.appendChild(field('Image URL', textInput(block, ['items', index, 'url'], { placeholder: 'https://… or attachment://file.png' })));
            grid.appendChild(field('Description', textInput(block, ['items', index, 'description'])));
            row.appendChild(grid);
            row.appendChild(itemTools(block, ['items'], index));
            items.appendChild(row);
        });
        items.appendChild(actionButton('Add item', { action: 'add-item', id: block.id, arr: JSON.stringify(['items']), factory: 'mediaItem', icon: 'add' }, 'add-btn'));
        wrap.appendChild(items);
        return wrap;
    }

    function bodySeparator(block) {
        const wrap = h('div', 'stack');
        const row = h('div', 'grid two');
        row.appendChild(field('Divider', checkInput(block, ['divider'], 'Show a line')));
        row.appendChild(field('Spacing', selectInput(block, ['spacing'], [
            { value: 'small', label: 'Small' },
            { value: 'large', label: 'Large' },
        ])));
        wrap.appendChild(row);
        return wrap;
    }

    function bodyCollapsible(block, depth) {
        const wrap = h('div', 'stack');
        const row = h('div', 'grid two');
        row.appendChild(field('Label', textInput(block, ['label'])));
        row.appendChild(field('Default', checkInput(block, ['open'], 'Expanded')));
        wrap.appendChild(row);
        wrap.appendChild(childrenBox(block, depth));
        return wrap;
    }

    function childrenBox(block, depth) {
        const wrap = h('div', 'children');
        const head = h('div', 'children-head');
        head.appendChild(h('h4', null, 'Inside this block'));
        const addTypes = block.type === 'section'
            ? [{ value: 'text', label: 'Text' }]
            : [
                { value: 'text', label: 'Text' },
                { value: 'section', label: 'Section' },
                { value: 'media', label: 'Media gallery' },
                { value: 'separator', label: 'Separator' },
                { value: 'role_buttons', label: 'Role buttons' },
                { value: 'role_select', label: 'Role select' },
                { value: 'action_menu', label: 'Action menu' },
                { value: 'collapsible', label: 'Collapsible' },
            ];
        const select = h('select', 'input compact');
        select.id = 'add-inside-' + block.id;
        addTypes.forEach(type => {
            const option = h('option', null, type.label);
            option.value = type.value;
            select.appendChild(option);
        });
        select.dataset.addInsideFor = block.id;
        const add = actionButton('Add inside', { action: 'add-inside', id: block.id, icon: 'add' }, 'add-btn secondary');
        add.textContent = '';
        add.appendChild(icon('add'));
        add.appendChild(h('span', null, 'Add'));
        head.appendChild(select);
        head.appendChild(add);
        wrap.appendChild(head);

        const list = h('div', 'nested-blocks');
        (block.children || []).forEach(child => {
            list.appendChild(renderBlock(child, depth + 1));
        });
        if (!(block.children || []).length) list.appendChild(h('p', 'hint', 'Empty. Add a block to start.'));
        wrap.appendChild(list);
        return wrap;
    }

    const BODY = {
        text: bodyText,
        embed: bodyEmbed,
        attachments: bodyAttachments,
        role_buttons: bodyRoleButtons,
        role_select: bodyRoleSelect,
        action_menu: bodyActionMenu,
        container: bodyContainer,
        section: bodySection,
        media: bodyMedia,
        separator: bodySeparator,
        collapsible: bodyCollapsible,
    };

    // ── block chrome ─────────────────────────────────────────────
    function renderBlock(block, depth) {
        const open = state.open.has(block.id);
        const article = h('article', 'block' + (open ? ' is-open' : ''));
        // A parent's header pins while its children scroll past it.
        if ((block.children || []).length) article.classList.add('has-children');
        article.dataset.blockId = block.id;
        // A stable hook for CSS, the acceptance suite and anyone reading the
        // DOM: the type chip is a label, not something to match on.
        article.dataset.blockType = block.type;
        article.style.setProperty('--depth', String(depth || 0));

        const head = h('div', 'block-head');
        const toggle = h('button', 'block-toggle');
        toggle.type = 'button';
        toggle.dataset.action = 'toggle';
        toggle.dataset.id = block.id;
        toggle.setAttribute('aria-expanded', String(open));
        toggle.setAttribute('aria-controls', 'body-' + block.id);
        toggle.appendChild(h('span', 'caret', open ? '▾' : '▸'));
        const typeInfo = D.BLOCK_TYPES[block.type] || {};
        toggle.appendChild(h('span', 'type-chip', typeInfo.short || typeInfo.label || block.type));
        // Summaries are the first line of the block, in its own direction:
        // Arabic rows must not be truncated from the wrong side.
        const summaryText = D.describe(block, state.doc);
        const summary = h('span', 'block-summary', summaryText);
        summary.dataset.summaryFor = block.id;
        summary.title = summaryText;
        summary.setAttribute('dir', 'auto');
        toggle.appendChild(summary);
        head.appendChild(toggle);

        const actions = h('div', 'block-actions');
        actions.appendChild(actionButton('Move up', { action: 'move-up', id: block.id, icon: 'up' }));
        actions.appendChild(actionButton('Move down', { action: 'move-down', id: block.id, icon: 'down' }));
        actions.appendChild(actionButton('Duplicate block', { action: 'duplicate-block', id: block.id, icon: 'copy' }));
        actions.appendChild(actionButton('Remove block', { action: 'remove-block', id: block.id, icon: 'trash' }, 'danger'));
        head.appendChild(actions);
        article.appendChild(head);

        if (open) {
            const body = h('div', 'block-body');
            body.id = 'body-' + block.id;
            const builder = BODY[block.type];
            if (builder) body.appendChild(builder(block, depth || 0));
            article.appendChild(body);
        }
        return article;
    }

    function renderBlocks() {
        const container = $('blocks');
        container.textContent = '';
        if (!state.doc.blocks.length) {
            const empty = h('div', 'empty');
            empty.appendChild(h('h3', null, 'No blocks yet'));
            empty.appendChild(h('p', null, 'Use + Add to start.'));
            container.appendChild(empty);
            return;
        }
        state.doc.blocks.forEach(block => container.appendChild(renderBlock(block, 0)));
        autosizeAll();
        // The workspace bar wraps differently at every width; the sticky
        // block headers sit below it, so they need its real height.
        measureTopbar();
    }

    function updateSummaries() {
        root.querySelectorAll('[data-summary-for]').forEach(node => {
            const found = findBlock(node.dataset.summaryFor);
            if (found) {
                const text = D.describe(found.block, state.doc);
                node.textContent = text;
                node.title = text;
            }
        });
        root.querySelectorAll('[data-counter-for]').forEach(node => {
            if (typeof node.updateCount === 'function') node.updateCount();
        });
        root.querySelectorAll('details.restrictions').forEach(node => {
            if (typeof node.updateRestrictions === 'function') node.updateRestrictions();
        });
        root.querySelectorAll('[data-attach-usage]').forEach(node => {
            const usage = attachmentUsage();
            node.textContent = usageText(usage);
            node.classList.toggle('over', usage.count > MAX_ATTACHMENTS ||
                usage.total > state.limits.totalBytesMax ||
                usage.overFile);
        });
    }

    // ── attachments: the same limits the old page enforces ───────
    function attachmentUsage() {
        const files = D.attachmentsOf(state.doc || { blocks: [] });
        const total = files.reduce((sum, file) => sum + (file.size || 0), 0);
        return {
            count: files.length,
            total: total,
            overFile: files.some(file => (file.size || 0) > state.limits.fileBytesMax),
        };
    }

    function usageText(usage) {
        usage = usage || attachmentUsage();
        return usage.count + ' / ' + MAX_ATTACHMENTS + ' files · ' +
            formatBytes(usage.total) + ' / ' + formatBytes(state.limits.totalBytesMax) + ' total · ' +
            formatBytes(state.limits.fileBytesMax) + ' per file' +
            (state.limits.verified ? '' : ' (server default)');
    }

    async function refreshUploadLimits() {
        try {
            const data = await apiJson(API + '/upload-limit');
            if (data && data.file_bytes_max) {
                state.limits = {
                    fileBytesMax: Number(data.file_bytes_max) || state.limits.fileBytesMax,
                    totalBytesMax: Number(data.total_bytes_max) || state.limits.totalBytesMax,
                    verified: data.verified === true,
                };
            }
        } catch (error) {
            // Keep the documented defaults; the usage line says so.
        }
        updateSummaries();
    }

    // ── the single, grouped Add menu ─────────────────────────────
    // What a block type is replaced by in the other format. Shown, not hidden:
    // an owner who taps Add → Embed in V2 must learn why there is no Embed.
    const FORMAT_REASONS = {
        embed: 'V2 uses Container instead',
    };

    function renderAddMenu() {
        const menu = $('add-menu');
        if (!menu) return;
        menu.textContent = '';
        ADD_GROUPS.forEach(group => {
            if (group.v2 && state.format !== 'v2') return;
            const types = [];
            const unavailable = [];
            group.types.forEach(type => {
                if (group.v2) { types.push(type); return; }
                const info = D.BLOCK_TYPES[type] || {};
                if (info.format === 'both' || info.format === state.format) {
                    types.push(type);
                } else if (FORMAT_REASONS[type]) {
                    unavailable.push(type);
                }
            });
            if (!types.length && !unavailable.length) return;
            menu.appendChild(h('p', 'menu-title', group.title));
            types.forEach(type => {
                const info = D.BLOCK_TYPES[type] || {};
                const button = h('button', 'menu-item');
                button.type = 'button';
                button.setAttribute('role', 'menuitem');
                button.dataset.action = 'add-block';
                button.dataset.type = type;
                button.appendChild(icon('add'));
                button.appendChild(h('span', null, info.label || type));
                menu.appendChild(button);
            });
            unavailable.forEach(type => {
                const info = D.BLOCK_TYPES[type] || {};
                const reason = FORMAT_REASONS[type];
                const button = h('button', 'menu-item is-unavailable');
                button.type = 'button';
                button.disabled = true;
                button.setAttribute('role', 'menuitem');
                button.setAttribute('aria-disabled', 'true');
                button.dataset.unavailable = type;
                button.title = (info.label || type) + ' — ' + reason;
                button.appendChild(h('span', null, info.label || type));
                button.appendChild(h('span', 'menu-note', reason));
                menu.appendChild(button);
            });
        });
    }

    // ── preview / payload / issues ───────────────────────────────
    function attachmentUrlMap() {
        const map = {};
        D.attachmentsOf(state.doc).forEach(file => {
            const url = state.urls.get(file.assetId);
            if (url) map['attachment://' + file.name] = url;
        });
        return map;
    }

    // ── preview: answer clicks locally ───────────────────────────
    // Nothing here sends, edits the server, or navigates the page. A click
    // explains what the real bot would do, and offers to open the block that
    // produced it.
    function docBlocksFlat() {
        const out = [];
        const walk = list => {
            (list || []).forEach(block => {
                out.push(block);
                if (block.children) walk(block.children);
            });
        };
        walk(state.doc && state.doc.blocks);
        return out;
    }

    function previewNodes() {
        const mount = $('preview');
        return mount ? Array.from(mount.querySelectorAll('[data-ne-item]')) : [];
    }

    function resolvePreviewNode(node) {
        const blocks = docBlocksFlat();
        const nodes = previewNodes();
        const customId = node.dataset.customId || '';
        if (node.dataset.neItem === 'select') {
            const isAction = customId.indexOf('act_sel') === 0;
            const kind = isAction ? 'action_menu' : 'role_select';
            const sameKind = blocks.filter(b => b.type === kind && (b.options || []).length);
            const domKind = nodes.filter(n => n.dataset.neItem === 'select' &&
                (n.dataset.customId || '').indexOf(isAction ? 'act_sel' : 'rr_sel') === 0);
            const index = domKind.indexOf(node);
            const block = sameKind[index];
            return block ? { blockId: block.id, block: block, kind: kind } : null;
        }
        // Buttons: match the role the payload names, newest-render-order first.
        const roleId = (customId.match(/^rr_(\d+)_draft$/) || [])[1];
        const actionSetId = (customId.match(/^act_btn_draft_(.+)$/) || [])[1];
        const url = node.dataset.neUrl || '';
        for (const block of blocks) {
            if (block.type !== 'role_buttons') continue;
            for (let i = 0; i < (block.buttons || []).length; i += 1) {
                const btn = block.buttons[i];
                const claimed = '$' + block.id + ':' + i;
                if (state.simClaimed && state.simClaimed.has(claimed)) continue;
                const kind = D.buttonKind(btn);
                const matches = url
                    ? (kind === 'link' && btn.url === url)
                    : (actionSetId !== undefined && actionSetId !== ''
                        ? (kind === 'action' && String(btn.actionSetId || '') === actionSetId)
                        : (roleId ? (kind === 'role' && String(btn.roleId || '') === roleId) : false));
                if (!matches) continue;
                if (!state.simClaimed) state.simClaimed = new Set();
                state.simClaimed.add(claimed);
                return { blockId: block.id, block: block, kind: 'role_buttons', button: btn, buttonIndex: i };
            }
        }
        return null;
    }

    function roleName(roleId) {
        const role = D.guildById(state.guildId).roles.find(r => r.id === String(roleId));
        return role ? role.name : 'an unknown role';
    }

    function panelRestriction(block) {
        if (!block || !block.panel) return '';
        const panel = block.panel;
        const parts = [];
        if (Number(panel.exclusive)) parts.push('one role at a time');
        if (Number(panel.maxRoles)) parts.push('up to ' + panel.maxRoles + ' role(s)');
        if (panel.requireConfirmation) parts.push('asks for confirmation first');
        return parts.join(' · ');
    }

    function simCard(spec) {
        const box = $('preview-sim');
        if (!box) return;
        box.textContent = '';
        box.hidden = false;
        const head = h('div', 'sim-head');
        head.appendChild(h('span', 'sim-badge', 'Preview'));
        head.appendChild(h('span', 'sim-title', spec.title || 'Simulated'));
        box.appendChild(head);
        if (spec.body) {
            const body = h('p', 'sim-body', spec.body);
            body.setAttribute('dir', 'auto');
            box.appendChild(body);
        }
        if (spec.restriction) box.appendChild(h('p', 'sim-restriction', spec.restriction));
        if (spec.note) box.appendChild(h('p', 'sim-restriction', spec.note));
        if ((spec.options || []).length) {
            const list = h('div', 'sim-actions');
            spec.options.forEach(option => {
                const button = h('button', 'sim-option', option.label);
                button.type = 'button';
                button.title = option.label;
                button.addEventListener('click', option.onClick);
                list.appendChild(button);
            });
            box.appendChild(list);
        }
        const actions = h('div', 'sim-actions');
        (spec.actions || []).forEach(action => {
            const button = h('button', 'btn ghost small', action.label);
            button.type = 'button';
            button.addEventListener('click', action.onClick);
            actions.appendChild(button);
        });
        if (spec.blockId) {
            const edit = h('button', 'btn secondary small', 'Edit this');
            edit.type = 'button';
            edit.dataset.simEdit = spec.blockId;
            edit.addEventListener('click', () => editBlockFromPreview(spec.blockId));
            actions.appendChild(edit);
        }
        if (actions.childNodes.length) box.appendChild(actions);
        if (box.scrollIntoView) box.scrollIntoView({ block: 'nearest' });
    }

    function hideSimCard() {
        const box = $('preview-sim');
        if (!box) return;
        box.hidden = true;
        box.textContent = '';
    }

    function editBlockFromPreview(blockId) {
        if (!blockId) return;
        state.open.add(blockId);
        renderBlocks();
        setTab('edit');
        const node = root.querySelector('.block[data-block-id="' + blockId + '"]');
        if (!node) return;
        node.classList.add('is-highlighted');
        if (node.scrollIntoView) node.scrollIntoView({ block: 'center', behavior: 'smooth' });
        const focusable = node.querySelector('textarea, input, select, button');
        if (focusable) focusable.focus({ preventScroll: true });
        setTimeout(() => node.classList.remove('is-highlighted'), 1400);
    }

    function onPreviewClick(event) {
        const spoiler = event.target.closest('.dc-spoiler');
        if (spoiler) {
            event.preventDefault();
            const key = spoiler.dataset.spoilerKey || spoiler.textContent;
            if (state.revealed.has(key)) state.revealed.delete(key);
            else state.revealed.add(key);
            spoiler.classList.toggle('is-revealed');
            return;
        }
        const shield = event.target.closest('.dc-spoiler-shield');
        if (shield) {
            event.preventDefault();
            const box = shield.closest('.dc-container');
            if (box) box.classList.remove('dc-container-spoiler');
            shield.remove();
            return;
        }
        const node = event.target.closest('[data-ne-item]');
        if (!node) return;
        // A preview click is never a navigation.
        if (node.tagName === 'A') event.preventDefault();
        state.simClaimed = new Set();
        const item = resolvePreviewNode(node);

        if (node.dataset.neUrl) {
            const url = node.dataset.neUrl;
            simCard({
                title: 'Link button',
                body: 'This would open ' + url,
                restriction: 'Nothing is sent; the link opens only if you confirm.',
                actions: [{
                    label: 'Open in a new tab',
                    onClick: () => {
                        try {
                            window.open(url, '_blank', 'noopener,noreferrer');
                        } catch (error) {
                            /* popup blocked: the URL is still shown above */
                        }
                    },
                }],
                blockId: item ? item.blockId : null,
            });
            return;
        }

        if (node.dataset.neItem === 'select') {
            return simulateSelect(node, item);
        }

        if (!item) {
            simCard({ title: 'Button', body: 'This control is part of a component this draft does not describe.' });
            return;
        }
        const block = item.block;
        const btn = item.button || {};
        if (D.buttonKind(btn) === 'action') {
            const set = (state.doc.actionSets || []).find(entry => entry.id === btn.actionSetId);
            const action = set && (set.actions || [])[0];
            simCard({
                title: btn.label || set && set.name || 'Action button',
                body: action && action.message
                    ? 'The bot would reply: “' + action.message + '”'
                    : (set ? 'This Action Set has no message yet.' : 'No Action Set is attached to this button yet.'),
                restriction: 'Saved in this draft. Sending Action buttons arrives with the send stage; nothing leaves this page.',
                blockId: block.id,
            });
            return;
        }
        const target = btn.roleId ? roleName(btn.roleId) : (btn.roleName || 'no role');
        const rule = btn.roleId
            ? 'The bot would add or remove the role “' + target + '”, depending on whether you already have it.'
            : 'This button has no role attached yet.';
        const restriction = panelRestriction(block);
        simCard({
            title: btn.label || 'Role button',
            body: rule,
            restriction: restriction
                ? 'This draft’s rule: ' + restriction + '. Server-side hierarchy checks are not simulated.'
                : 'No panel rule is configured in this draft. Server-side hierarchy checks are not simulated.',
            blockId: block.id,
        });
    }

    function simulateSelect(node, item) {
        if (!item) {
            simCard({ title: 'Select menu', body: 'This menu could not be matched to a block in the draft.' });
            return;
        }
        const block = item.block;
        const options = block.options || [];
        const isAction = item.kind === 'action_menu';
        simCard({
            title: block.placeholder || (isAction ? 'Action menu' : 'Role select'),
            body: isAction
                ? 'Choosing an option would run its Action Set reply. Pick one to preview the text.'
                : 'Choosing a role would give or take that role. Pick one to preview.',
            restriction: 'Range: ' + (block.minValues || 1) + '–' + (block.maxValues || 1) + ' choice(s).',
            options: options.map(option => ({
                label: (option.emoji ? option.emoji + ' ' : '') + (option.label || option.roleName || 'Option'),
                onClick: () => showOptionSimulation(block, option, isAction, item),
            })),
            blockId: block.id,
        });
    }

    function showOptionSimulation(block, option, isAction, item) {
        const label = option.label || option.roleName || 'Option';
        if (!isAction) {
            simCard({
                title: label,
                body: option.roleId
                    ? 'The bot would add or remove the role “' + roleName(option.roleId) + '”.'
                    : 'This option has no role attached yet.',
                restriction: panelRestriction(block)
                    ? 'This draft’s rule: ' + panelRestriction(block) + '.'
                    : 'No restriction is configured in this draft.',
                options: (block.options || []).map(next => ({
                    label: (next.emoji ? next.emoji + ' ' : '') + (next.label || next.roleName || 'Option'),
                    onClick: () => showOptionSimulation(block, next, isAction, item),
                })),
                blockId: block.id,
            });
            return;
        }
        const set = (state.doc.actionSets || []).find(entry => entry.id === option.actionSetId);
        const action = set && (set.actions || [])[0];
        simCard({
            title: label,
            body: action && action.message
                ? 'The bot would reply: “' + action.message + '”'
                : (set ? 'This Action Set has no message yet.' : 'No Action Set is attached to this option yet.'),
            restriction: set
                ? 'Action Set “' + (set.name || 'unnamed') + '”' + (action && action.public ? ' · posted publicly' : ' · posted privately') + '. Simulated only.'
                : 'Previewing sends nothing; only the Send button does.',
            options: (block.options || []).map(next => ({
                label: (next.emoji ? next.emoji + ' ' : '') + (next.label || 'Option'),
                onClick: () => showOptionSimulation(block, next, isAction, item),
            })),
            blockId: block.id,
        });
    }

    // Names for <@&role> and <#channel> in the preview, from the server's own
    // lists (the same ones the pickers use). Unknown ids fall back to the id.
    function mentionLookups() {
        const guild = D.guildById(state.guildId) || {};
        const roles = {};
        const channels = {};
        (guild.roles || []).forEach(role => { roles[role.id] = { name: role.name, color: role.color }; });
        (guild.channels || []).forEach(channel => { channels[channel.id] = { name: channel.name }; });
        return { roles: roles, channels: channels };
    }

    function renderPreview() {
        const payload = D.toPayload(state.doc);
        state.payload = payload;
        P.render($('preview'), payload, {
            attachmentUrls: attachmentUrlMap(),
            revealed: state.revealed,
            lookups: mentionLookups(),
        });
        renderLooseFiles();
        hideSimCard();
        state.simClaimed = new Set();
        $('payload-json').textContent = JSON.stringify(payload, null, 2);
        $('payload-meta').textContent = payload.components
            ? D.v2Budget(payload).components + ' components · ' + D.v2Budget(payload).textChars + ' text characters'
            : (payload.embeds || []).length + ' embeds · ' + (payload.components || []).length + ' action rows';
    }

    // Files no embed points at are posted under the message, so preview them.
    // V2 files appear only where a block places them.
    function renderLooseFiles() {
        if (state.doc.format === 'v2') return;
        const used = JSON.stringify(state.payload);
        const files = sendFiles().filter(file => used.indexOf('attachment://' + file.name) === -1);
        if (!files.length) return;
        const urls = attachmentUrlMap();
        const strip = h('div', 'dc-files');
        files.forEach(file => {
            const url = urls['attachment://' + file.name];
            if (url && /^image\//.test(file.mime)) {
                const img = h('img', 'dc-image');
                img.src = url;
                img.alt = file.name;
                strip.appendChild(img);
            } else {
                strip.appendChild(h('div', 'dc-embed', '\uD83D\uDCCE ' + file.name + ' \u00B7 ' + formatBytes(file.size)));
            }
        });
        $('preview').appendChild(strip);
    }

    // Classic's phone badge: how many buttons, role selects and action menus.
    function renderTabBadge() {
        const legacy = state.format === 'classic' ? L.toSendPayload(state.doc) : {};
        const counts = ['buttons', 'select_menus', 'action_select_menus'].map(key => (legacy[key] || []).length);
        $('tab-preview').textContent = counts.some(Boolean)
            ? 'Preview · ' + counts[0] + 'b / ' + counts[1] + 'r / ' + counts[2] + 'a' : 'Preview';
    }

    function renderBudget() {
        const budget = $('budget');
        if (!state.doc) return;
        updatePortableBanner();
        renderTabBadge();
        const payload = state.payload || D.toPayload(state.doc);
        if (state.format === 'v2') {
            const b = D.v2Budget(payload);
            budget.innerHTML = '';
            budget.appendChild(budgetItem('Components', b.components, 40));
            budget.appendChild(budgetItem('Text', b.textChars, 4000));
        } else {
            const b = D.classicBudget(state.doc, payload);
            budget.innerHTML = '';
            budget.appendChild(budgetItem('Content', b.content, 2000));
            budget.appendChild(budgetItem('Embeds', b.embeds, 10));
            budget.appendChild(budgetItem('Rows', b.rows, 5));
        }
    }

    function budgetItem(label, value, max) {
        const item = h('span', 'budget-item' + (value > max ? ' over' : ''));
        item.appendChild(h('strong', null, String(value)));
        item.appendChild(h('span', null, ' / ' + max + ' ' + label.toLowerCase()));
        item.title = label + ': ' + value + ' of ' + max;
        return item;
    }

    function renderIssues() {
        const box = $('issues');
        const strip = $('problems-btn');
        box.textContent = '';
        const errors = state.issues.filter(i => i.severity === 'error');
        const warnings = state.issues.filter(i => i.severity === 'warn');
        const total = errors.length + warnings.length;
        if (strip) {
            strip.textContent = total === 0
                ? 'No problems'
                : total + ' problem' + (total === 1 ? '' : 's');
            strip.className = 'problems-btn ' +
                (total === 0 ? 'is-ok' : (errors.length ? 'has-errors' : 'has-warnings'));
            strip.dataset.count = String(total);
            strip.title = total === 0
                ? 'Everything the send stage checks passes'
                : errors.length + ' error(s), ' + warnings.length + ' warning(s) — tap to see them';
        }
        if (!total) {
            box.appendChild(h('p', 'issue ok', '✓ No problems'));
            if (panelOpen('problems')) NP.close();
            return;
        }
        const summary = h('p', 'issue-summary');
        summary.textContent = errors.length + ' error' + (errors.length === 1 ? '' : 's') +
            ' · ' + warnings.length + ' warning' + (warnings.length === 1 ? '' : 's');
        box.appendChild(summary);
        const list = h('ul', 'issue-list');
        errors.concat(warnings).forEach(issue => {
            const item = h('li', 'issue ' + issue.severity);
            if (issue.blockId) {
                const button = h('button', 'issue-link');
                button.type = 'button';
                button.dataset.action = 'goto-block';
                button.dataset.id = issue.blockId;
                button.textContent = issue.message;
                item.appendChild(button);
            } else {
                item.textContent = issue.message;
            }
            list.appendChild(item);
        });
        box.appendChild(list);
    }

    // ── save state ───────────────────────────────────────────────
    function renderSave() {
        const status = state.save;
        const text = $('save-status');
        const dot = $('save-dot');
        const online = state.net.online;
        dot.className = 'dot ' + (online ? status.status : 'offline');
        const retry = $('retry-save');
        const review = $('conflict-btn');
        const restore = $('restore-btn');
        retry.hidden = status.status !== 'error' || Boolean(state.conflict);
        review.hidden = !state.conflict;
        if (restore) {
            restore.hidden = !state.restorable;
            // A phone bar cannot hold the draft line, the restore button and
            // the template line at once; the template line steps aside (the
            // Save button still shows saved vs unsaved).
            const bar = restore.closest('.statusbar');
            if (bar) bar.classList.toggle('has-restore', !restore.hidden);
        }
        const clock = time => new Date(time).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

        if (state.conflict) {
            text.textContent = 'Another tab saved this draft · nothing was overwritten';
        } else if (status.status === 'error') {
            text.textContent = 'Save failed: ' + status.error + ' (your edits are still here)';
        } else if (status.status === 'saving') {
            text.textContent = online ? 'Saving…' : 'Offline · saving on this device…';
        } else if (status.status === 'dirty') {
            text.textContent = online ? 'Unsaved changes…' : 'Offline · unsaved changes…';
        } else if (status.status === 'saved') {
            const at = status.at ? clock(status.at) : '';
            text.textContent = (online ? 'Saved on this device' : 'Offline · saved on this device') +
                (at ? ' · ' + at : '');
        } else if (status.status === 'loading') {
            text.textContent = 'Loading draft…';
        } else {
            text.textContent = online ? 'New draft · nothing saved yet' : 'Offline · new draft';
        }
        renderDraftMeta();
        renderTemplateState();
    }

    // ── several named drafts, all on this device ─────────────────
    function draftStatus(text, kind) {
        const node = $('draft-status');
        if (!node) return;
        node.textContent = text || '';
        node.className = 'dialog-status' + (kind ? ' ' + kind : '');
    }

    async function refreshDraftList() {
        const list = $('draft-list');
        let drafts = [];
        try {
            drafts = await window.NeroDraft.listDrafts(state.guildId, state.format);
        } catch (error) {
            draftStatus('Could not list drafts: ' + (error.message || error), 'error');
            drafts = [];
        }
        const active = window.NeroDraft.activeId(state.guildId, state.format);
        state.draftList = drafts;
        const note = $('draft-note');
        if (note) note.textContent = String(Math.max(drafts.length, 1));
        list.textContent = '';
        if (!drafts.length) {
            list.appendChild(h('p', 'hint', 'No draft stored for this server yet; the first keystroke creates one.'));
            return;
        }
        drafts.forEach(draft => {
            const row = h('div', 'draft-row' + (draft.id === active ? ' is-current' : ''));
            row.dataset.draftId = draft.id;
            const main = h('div', 'draft-main');
            const name = h('strong', 'draft-name', draft.name);
            name.dataset.role = 'draft-name';
            main.appendChild(name);
            const when = draft.updatedAt
                ? new Date(draft.updatedAt).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
                : 'never saved';
            main.appendChild(h('span', 'hint', (draft.id === active ? 'Open now · ' : '') + when));
            row.appendChild(main);
            const tools = h('div', 'draft-tools');
            if (draft.id !== active) {
                const open = actionButton('Open “' + draft.name + '”', { action: 'open-draft', id: draft.id }, 'btn small secondary');
                open.className = 'btn small secondary';
                open.textContent = 'Open';
                tools.appendChild(open);
            }
            const del = document.createElement('button');
            del.type = 'button';
            del.className = 'btn small ghost';
            del.dataset.action = 'delete-draft';
            del.dataset.id = draft.id;
            del.dataset.name = draft.name;
            del.dataset.armed = '';
            del.textContent = 'Delete';
            tools.appendChild(del);
            row.appendChild(tools);
            list.appendChild(row);
        });
    }

    async function openDrafts() {
        draftStatus('');
        $('new-draft-name').value = '';
        await refreshDraftList();
        openDialog('drafts-dialog');
    }

    async function switchDraft(id, name) {
        if (id === window.NeroDraft.activeId(state.guildId, state.format)) {
            closeDialog('drafts-dialog');
            return;
        }
        await flushSave();
        window.NeroDraft.setActive(state.guildId, state.format, id);
        unbindTemplate();
        await loadCurrent();
        closeDialog('drafts-dialog');
        toast('Opened draft “' + (name || state.draftName) + '”');
    }

    async function createDraftFromDialog() {
        const input = $('new-draft-name');
        const name = (input.value || '').trim();
        if (!name) {
            draftStatus('Name the draft first.', 'error');
            input.focus();
            return;
        }
        if (state.draftList.length >= 12) {
            draftStatus('Twelve drafts is the limit for one server; delete one first.', 'error');
            return;
        }
        await flushSave();
        let id;
        try {
            id = await window.NeroDraft.createDraft(state.guildId, state.format, name);
        } catch (error) {
            draftStatus('Could not create the draft: ' + (error.message || error), 'error');
            return;
        }
        unbindTemplate();
        await loadCurrent();
        await refreshDraftList();
        closeDialog('drafts-dialog');
        toast('New draft “' + name + '”');
        return id;
    }

    // ── starters: ready examples, each a draft of its own ──────────
    // A starter never edits the open document and never touches a template:
    // it creates a new draft, switches to it, and says so.
    async function openStarters() {
        starterStatus('');
        renderStarters();
        openDialog('starters-dialog');
        const first = $('starter-list') && $('starter-list').querySelector('button.starter');
        if (first) first.focus();
    }

    function renderStarters() {
        const list = $('starter-list');
        if (!list) return;
        list.textContent = '';
        const starters = window.NeroStarters ? window.NeroStarters.list(state.format) : [];
        if (!starters.length) {
            list.appendChild(h('p', 'hint', 'No starter fits this message format.'));
            return;
        }
        starters.forEach(entry => {
            const card = h('button', 'starter');
            card.type = 'button';
            card.dataset.starter = entry.id;
            card.appendChild(h('span', 'starter-name', entry.label));
            card.appendChild(h('span', 'starter-note', entry.note));
            card.appendChild(h('span', 'starter-go', 'Start'));
            list.appendChild(card);
        });
    }

    function starterStatus(text, kind) {
        const node = $('starter-status');
        if (!node) return;
        node.textContent = text || '';
        node.className = 'dialog-status' + (kind ? ' ' + kind : '');
    }

    async function startFromStarter(id) {
        const entry = window.NeroStarters ? window.NeroStarters.entry(id) : null;
        if (!entry) return null;
        if (entry.formats.indexOf(state.format) === -1) {
            starterStatus('“' + entry.label + '” is not available in this format.', 'error');
            return null;
        }
        if (state.draftList.length >= 12) {
            starterStatus('Twelve drafts is the limit for one server; delete one first.', 'error');
            return null;
        }
        const doc = window.NeroStarters.build(id, state.guildId, state.format);
        if (!doc) {
            starterStatus('That starter could not be built.', 'error');
            return null;
        }
        // The open draft is saved first, so starting a starter can never cost
        // work that was already on screen.
        await flushSave();
        let draftId;
        try {
            draftId = await window.NeroDraft.createDraft(state.guildId, state.format, entry.label, doc);
        } catch (error) {
            starterStatus('Could not create the draft: ' + (error.message || error), 'error');
            return null;
        }
        unbindTemplate();
        await loadCurrent();
        closeDialog('starters-dialog');
        toast('New draft “' + entry.label + '” — nothing was replaced');
        return draftId;
    }

    async function deleteDraftRow(button) {
        const id = button.dataset.id;
        const name = button.dataset.name || 'this draft';
        if (button.dataset.armed !== 'yes') {
            button.dataset.armed = 'yes';
            button.textContent = 'Delete?';
            draftStatus('Tap Delete again to remove “' + name + '”.', 'error');
            return;
        }
        button.dataset.armed = '';
        button.textContent = 'Delete';
        const active = window.NeroDraft.activeId(state.guildId, state.format);
        try {
            await window.NeroDraft.deleteDraftNamed(state.guildId, state.format, id);
        } catch (error) {
            draftStatus('Not deleted: ' + (error.message || error), 'error');
            return;
        }
        if (id === active) {
            const remaining = await window.NeroDraft.listDrafts(state.guildId, state.format);
            const next = remaining[0] ? remaining[0].id : 'default';
            window.NeroDraft.setActive(state.guildId, state.format, next);
            unbindTemplate();
            await loadCurrent();
        }
        await refreshDraftList();
        draftStatus('Deleted “' + name + '”.', 'ok');
    }

    function closeDialog(id) {
        const dialog = $(id);
        if (dialog && dialog.open) dialog.close();
    }

    function renderDraftMeta() {
        if (!state.doc) return;
        const guild = D.guildById(state.guildId);
        const files = D.attachmentsOf(state.doc).length;
        $('draft-meta').textContent = guild.name + ' · ' +
            (state.draftName ? 'draft “' + state.draftName + '” · ' : '') +
            (state.format === 'v2' ? 'Components V2' : 'Classic') + ' · ' +
            (files ? files + ' attachment' + (files === 1 ? '' : 's') : 'no attachments') +
            '';
    }

    // ── save as a named template ─────────────────────────────────
    // The draft keeps autosaving to this device (its own, separate line in
    // the status bar). This is the other thing: a named template on the
    // server that survives a cleared browser.
    // Key order is not meaning, and the row that comes back from the server
    // is not in the order we sent it: compare a sorted serialisation so a
    // reload cannot turn "saved" into "unsaved" on its own.
    function stableJson(value) {
        if (Array.isArray(value)) return '[' + value.map(stableJson).join(',') + ']';
        if (value && typeof value === 'object') {
            return '{' + Object.keys(value).sort().map(key =>
                JSON.stringify(key) + ':' + stableJson(value[key])).join(',') + '}';
        }
        return JSON.stringify(value === undefined ? null : value);
    }

    function templateSnapshot() {
        try {
            return stableJson(L.toLegacy(state.doc));
        } catch (error) {
            return '';
        }
    }

    function templateDirty() {
        if (!state.template.name) return true;
        const now = templateSnapshot();
        if (now === state.template.snapshot) return false;
        try {
            // A snapshot stored before round 6 is a plain JSON.stringify; key
            // order must not make an unchanged message look edited.
            return stableJson(JSON.parse(state.template.snapshot)) !== now;
        } catch (error) {
            return true;
        }
    }

    function renderTemplateState() {
        const button = $('save-btn');
        const line = $('template-state');
        if (!button || !line || !state.doc) return;
        if (state.format === 'v2') {
            button.disabled = true;
            button.dataset.state = 'blocked';
            button.title = 'V2 templates need a storage format of their own — keep a local draft or export JSON for now.';
            line.hidden = false;
            line.textContent = 'Template: not for V2 yet';
            line.title = 'V2 templates need a storage format of their own. The local draft still saves on this device, and Import / Export keeps a JSON copy.';
            line.className = 'template-state is-blocked';
            return;
        }
        button.disabled = false;
        button.title = 'Save this message as a named template (Ctrl S)';
        if (!state.template.name) {
            button.dataset.state = 'new';
            // Nothing to report until the message is a template: the Save
            // button already says what it will do.
            line.hidden = true;
            line.textContent = '';
            line.title = '';
            line.className = 'template-state';
            return;
        }
        const dirty = templateDirty();
        button.dataset.state = dirty ? 'dirty' : 'saved';
        line.hidden = false;
        if (state.template.blocked) {
            // The row as stored cannot be written back exactly, so Save must
            // not replace it. The button still opens the save dialog, which
            // offers a new name instead.
            button.dataset.state = 'blocked';
            button.title = 'This template cannot be written back exactly — Save offers a new template instead of replacing it.';
            line.textContent = 'Template “' + state.template.name + '” · read-only here';
            line.title = 'This row holds values the editor cannot write back exactly. ' +
                'Saving offers a new template and leaves “' + state.template.name + '” untouched.';
            line.className = 'template-state is-blocked';
            return;
        }
        line.textContent = dirty
            ? 'Template “' + state.template.name + '” · unsaved'
            : 'Template “' + state.template.name + '” · saved';
        line.title = dirty
            ? 'This message has changes the template “' + state.template.name + '” does not have. Save (Ctrl S) updates that template.'
            : 'Saved as the template “' + state.template.name + '”. The local draft saves separately.';
        line.className = 'template-state ' + (dirty ? 'is-dirty' : 'is-saved');
    }

    function bindTemplate(name, extra) {
        state.template = Object.assign({
            name: name, snapshot: templateSnapshot(), at: Date.now(),
            shape: 'wrapped', blocked: false, kept: 0,
        }, extra || {});
        renderTemplateState();
        // The draft record carries the binding, so a reload lands on the same
        // template instead of forgetting it. A save writes the document too:
        // the message and the template now hold the same thing, and a reload
        // straight after it must agree.
        return persistBinding(true);
    }

    function unbindTemplate() {
        state.template = { name: '', snapshot: '', at: null, shape: 'wrapped', blocked: false, kept: 0 };
        renderTemplateState();
        persistBinding();
    }

    function persistBinding(full) {
        if (!state.booted || !state.doc || state.format === 'v2') return Promise.resolve();
        if (full) return saveNow().catch(() => {});
        return window.NeroDraft.saveTemplateBinding(state.guildId, state.format, templateMeta())
            .catch(() => {});
    }

    // What the draft record keeps about the binding (small on purpose).
    function templateMeta() {
        if (!state.template.name) return null;
        return {
            name: state.template.name,
            snapshot: state.template.snapshot,
            at: state.template.at,
            shape: state.template.shape || 'wrapped',
            blocked: !!state.template.blocked,
        };
    }

    function saveNameStatus(text, kind) {
        const node = $('save-name-status');
        if (!node) return;
        node.textContent = text || '';
        node.className = 'dialog-status' + (kind ? ' ' + kind : '');
    }

    function openSaveNameDialog(mode, preset, extra) {
        state.saveDialog = Object.assign({ mode: mode || 'name' }, extra || {});
        const input = $('save-template-name');
        input.value = preset || '';
        const cannot = mode === 'cannot';
        $('save-name-title').textContent = cannot
            ? 'Save this as a new template instead'
            : (mode === 'overwrite' ? 'Overwrite this template?' : 'Save as a template');
        if (cannot) {
            $('save-name-note').textContent = 'The template “' + state.saveDialog.blockedName +
                '” cannot be written back exactly as it is stored, so replacing it would lose data. ' +
                'The new name below keeps the original untouched.' +
                (state.saveDialog.why ? ' ' + state.saveDialog.why : '');
        } else {
            $('save-name-note').textContent = mode === 'overwrite'
                ? 'A template called “' + preset + '” already exists on this server. Saving replaces it for everyone.'
                : 'Name the template. It is stored on the server and can be loaded into any message later.';
        }
        $('save-name-confirm').textContent = cannot
            ? 'Save as new'
            : (mode === 'overwrite' ? 'Overwrite template' : 'Save template');
        saveNameStatus('');
        openDialog('save-name-dialog');
        input.focus();
        if (preset) input.select();
    }

    async function saveFromBar() {
        if (state.format === 'v2') {
            toast('V2 saves as a template once V2 storage exists — the local draft is already saving.');
            return;
        }
        if (state.template.name) {
            const result = await writeTemplate(state.template.name);
            if (!result.ok && !result.needsNewName) toast(result.message);
            return;
        }
        openSaveNameDialog('name');
    }

    async function confirmSaveName() {
        const name = ($('save-template-name').value || '').trim().toLowerCase();
        if (!name) {
            saveNameStatus('Name the template first.', 'error');
            $('save-template-name').focus();
            return;
        }
        if (state.saveDialog.mode === 'cannot' && name === state.saveDialog.blockedName) {
            saveNameStatus('That is the template that cannot be written back. Pick another name.', 'error');
            return;
        }
        const exists = state.templates.indexOf(name) !== -1;
        if (exists && name !== state.template.name && state.saveDialog.mode !== 'overwrite') {
            openSaveNameDialog('overwrite', name);
            return;
        }
        const result = await writeTemplate(name);
        if (!result.ok && !result.needsNewName) saveNameStatus(result.message, 'error');
    }

    // The row the server holds for a name right now, or null.
    async function fetchRow(name) {
        try {
            const data = await apiJson(API + '/template/' + encodeURIComponent(name));
            if (!data || !data.template) return null;
            return {
                doc: data.template,
                raw: data.raw || data.template,
                shape: data.legacy_shape === 'flat' ? 'flat' : 'wrapped',
            };
        } catch (error) {
            return null;
        }
    }

    // Would loading that row and saving it back unchanged change anything?
    function rowSurvives(row) {
        const check = L.fromLegacy(row.doc, {
            guildId: state.guildId, row: row.raw, shape: row.shape,
        });
        if (!check.doc) return { ok: false, diff: [], why: 'That row could not be read.' };
        return {
            ok: !check.report.blocked,
            diff: check.report.diff || [],
            why: (check.report.unmapped || []).filter(u => u.blocking)
                .map(u => u.where + ' — ' + u.why).join(' · '),
        };
    }

    async function writeTemplate(name, opts) {
        opts = opts || {};
        const target = String(name || '').trim().toLowerCase();
        if (state.format === 'v2') {
            return { ok: false, message: 'V2 cannot be stored in embed_templates yet.' };
        }
        if (!target) return { ok: false, message: 'Name the template first.' };

        // 1. What would this replace? Ask before writing anything.
        const previous = await fetchRow(target);
        if (previous) {
            const verdict = rowSurvives(previous);
            if (!verdict.ok && !opts.confirmedLoss) {
                openSaveNameDialog('cannot', suggestNewName(target), {
                    blockedName: target,
                    why: verdict.why,
                });
                return { ok: false, message: 'Not saved: this template cannot be written back exactly.', needsNewName: true };
            }
        }
        // 2. The row that is about to be replaced stays on this device.
        if (previous) {
            try {
                await window.NeroDraft.saveRowBackup(state.guildId, state.format, target,
                    previous.raw, previous.shape);
                await refreshTemplateBackup(target);
            } catch (error) {
                /* a backup we could not keep must not stop a save the owner asked for */
            }
        }

        const legacy = L.toLegacy(state.doc);
        const body = Object.assign({ name: target }, legacy);
        // A bare-embed row keeps its shape; a full document stays a document.
        if (!Object.prototype.hasOwnProperty.call(legacy, 'embeds')) body.flat = true;
        else if (previous && previous.shape === 'flat') body.flat = true;
        saveNameStatus('Saving…');
        try {
            await apiJson(API + '/template/save', {
                method: 'POST', body: JSON.stringify(body), headers: SAVE_HEADERS,
            });
            saveNameStatus('Saved “' + target + '”.', 'ok');
            await refreshTemplates();
            const select = $('template-select');
            if (select) select.value = target;
            const nameField = $('template-name');
            if (nameField) nameField.value = target;
            const dialog = $('save-name-dialog');
            if (dialog && dialog.open) dialog.close();
            // Read the row we just wrote back to see whether it survives its
            // own round trip; that is what the next Save must believe.
            const shape = body.flat ? 'flat' : 'wrapped';
            const verify = L.fromLegacy(legacy, {
                guildId: state.guildId, row: legacy, shape: shape,
            });
            await bindTemplate(target, {
                snapshot: stableJson(legacy),
                shape: shape,
                blocked: !!(verify.report && verify.report.blocked),
                kept: (verify.report && verify.report.kept ? verify.report.kept.length : 0),
            });
            toast('Saved as template “' + target + '”');
            return { ok: true, message: 'Saved “' + target + '”.' };
        } catch (error) {
            const message = 'Not saved: ' + apiErrorText(error);
            saveNameStatus(message, 'error');
            return { ok: false, message: message };
        }
    }

    function suggestNewName(base) {
        const name = String(base || 'template').slice(0, 54);
        for (let i = 2; i < 40; i += 1) {
            const candidate = name + '-' + i;
            if (state.templates.indexOf(candidate) === -1) return candidate;
        }
        return name + '-new';
    }

    function scheduleSave() {
        if (!state.booted) return;
        state.save.status = 'dirty';
        renderSave();
        clearTimeout(state.saveTimer);
        state.saveTimer = setTimeout(saveNow, SAVE_DELAY);
    }

    async function saveNow() {
        clearTimeout(state.saveTimer);
        if (!state.doc) return;
        if (state.conflict) {
            // Another tab holds a newer copy. Ask first; never overwrite.
            state.save = { status: 'dirty', error: null, at: state.save.at };
            renderSave();
            return;
        }
        const seq = ++state.saveSeq;
        const guild = state.guildId;
        const format = state.format;
        const snapshot = D.cloneDoc(state.doc);
        const assets = new Map(state.assets);
        state.save = { status: 'saving', error: null, at: state.save.at };
        renderSave();
        try {
            const result = await window.NeroDraft.saveDraft(guild, format, snapshot, assets,
                { template: templateMeta() });
            if (seq !== state.saveSeq) return;
            state.save = { status: 'saved', error: null, at: result.updatedAt };
            announceDraft(savedKey(guild, format), P.hash(JSON.stringify(snapshot)), result.updatedAt);
        } catch (error) {
            if (seq !== state.saveSeq) return;
            state.save = { status: 'error', error: error.message || String(error), at: null };
        }
        renderSave();
    }

    // ── two tabs, one draft ──────────────────────────────────────
    // Each tab says when it saved. A tab that hears about a save it did not
    // make asks which copy to keep instead of writing over it.
    const TAB_ID = 'tab-' + Math.random().toString(36).slice(2, 10);
    let draftChannel = null;

    function savedKey(guildId, format) {
        return String(guildId) + ':' + (format === 'v2' ? 'v2' : 'classic');
    }

    function openDraftChannel() {
        if (draftChannel || typeof window.BroadcastChannel !== 'function') return;
        try {
            draftChannel = new window.BroadcastChannel('nero-draft');
        } catch (error) {
            draftChannel = null;
            return;
        }
        draftChannel.onmessage = event => {
            const data = event.data || {};
            if (!data || data.tabId === TAB_ID) return;
            if (data.key !== savedKey(state.guildId, state.format)) return;
            if (!state.doc) return;
            if (data.hash === P.hash(JSON.stringify(state.doc))) return;
            state.conflict = { tabId: data.tabId, at: data.at, hash: data.hash };
            renderSave();
            openConflict();
        };
    }

    function announceDraft(key, hash, at) {
        openDraftChannel();
        if (!draftChannel) return;
        try {
            draftChannel.postMessage({ tabId: TAB_ID, key: key, hash: hash, at: at });
        } catch (error) {
            /* channel closed */
        }
    }

    function openConflict() {
        if (!state.conflict) return;
        const when = $('conflict-when');
        if (when) {
            when.textContent = state.conflict.at
                ? 'at ' + new Date(state.conflict.at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
                : 'just now';
        }
        openDialog('conflict-dialog');
    }

    function resolveConflict(choice) {
        closeDialog('conflict-dialog');
        if (choice === 'later') {
            renderSave();
            return;
        }
        if (choice === 'mine') {
            state.conflict = null;
            renderSave();
            saveNow();
            toast('Keeping this tab’s copy');
            return;
        }
        if (choice === 'theirs') {
            // The local copy is not thrown away: it becomes the restorable one.
            keepRestorable('this tab before loading the other tab')
                .catch(() => {})
                .then(async () => {
                    state.conflict = null;
                    const loaded = await window.NeroDraft.loadDraft(state.guildId, state.format).catch(() => null);
                    if (loaded && loaded.doc) {
                        pushHistory('other-tab');
                        state.doc = normalizeDoc(loaded.doc);
                        state.assets = loaded.assets || new Map();
                        rebuildUrls();
                        renderBlocks();
                        renderAddMenu();
                        renderTargets();
                        commit({ save: false });
                        state.save = { status: 'saved', error: null, at: loaded.updatedAt || null };
                    }
                    renderSave();
                    toast('Loaded the other tab’s draft');
                });
        }
    }

    // ── the one restorable copy ──────────────────────────────────
    async function keepRestorable(label) {
        if (!state.doc) return null;
        try {
            const saved = await window.NeroDraft.saveRestore(
                state.guildId, state.format, D.cloneDoc(state.doc), label);
            state.restorable = { label: saved.label, at: saved.updatedAt };
            renderSave();
            return saved;
        } catch (error) {
            return null;
        }
    }

    async function restorePrevious() {
        if (state.restoreBusy) return;
        state.restoreBusy = true;
        const restore = $('restore-btn');
        if (restore) restore.disabled = true;
        try {
            const stored = await window.NeroDraft.loadRestore(state.guildId, state.format);
            if (!stored || !stored.doc) {
                toast('No restorable copy on this device');
                return;
            }
            const current = D.cloneDoc(state.doc);
            pushHistory('restore');
            state.doc = normalizeDoc(stored.doc);
            state.open = new Set();
            rebuildUrls();
            renderBlocks();
            renderAddMenu();
            renderTargets();
            commit({ save: false });
            await saveNow();
            // Restoring is itself reversible: keep the copy it replaced.
            try {
                await window.NeroDraft.saveRestore(state.guildId, state.format, current, 'before restore');
                state.restorable = { label: 'before restore', at: new Date().toISOString() };
            } catch (error) {
                state.restorable = null;
            }
            renderSave();
            toast('Previous draft restored');
        } catch (error) {
            toast('Could not restore: ' + (error.message || error));
        } finally {
            state.restoreBusy = false;
            if (restore) restore.disabled = false;
        }
    }

    async function flushSave() {
        if (state.save.status === 'dirty' || state.save.status === 'saving') await saveNow();
    }

    // ── undo / redo ──────────────────────────────────────────────
    // A snapshot is pushed BEFORE a mutation. Typing coalesces per field so
    // one Ctrl+Z does not walk back one character at a time, while a
    // structural change (add/remove/move/import) is always its own step.
    function pushHistory(key) {
        if (!state.doc) return;
        const now = Date.now();
        if (key && key === state.history.lastKey &&
            now - state.history.lastAt < HISTORY_COALESCE_MS) {
            state.history.lastAt = now;
            return;
        }
        state.history.past.push(JSON.stringify(state.doc));
        while (state.history.past.length > HISTORY_LIMIT) state.history.past.shift();
        state.history.future = [];
        state.history.lastKey = key || null;
        state.history.lastAt = now;
        renderHistoryButtons();
    }

    function renderHistoryButtons() {
        const undoBtn = $('undo-btn');
        const redoBtn = $('redo-btn');
        if (undoBtn) undoBtn.disabled = !state.history.past.length;
        if (redoBtn) redoBtn.disabled = !state.history.future.length;
    }

    function applySnapshot(json) {
        const doc = normalizeDoc(JSON.parse(json));
        if (!doc) return;
        state.doc = doc;
        state.open = new Set(Array.from(state.open).filter(id => !!findBlock(id)));
        rebuildUrls();
        renderBlocks();
        renderAddMenu();
        renderTargets();
        commit();
        renderHistoryButtons();
    }

    function undo() {
        if (!state.history.past.length) return;
        state.history.future.push(JSON.stringify(state.doc));
        applySnapshot(state.history.past.pop());
        state.history.lastKey = null;
        toast('Undone');
    }

    function redo() {
        if (!state.history.future.length) return;
        state.history.past.push(JSON.stringify(state.doc));
        applySnapshot(state.history.future.pop());
        state.history.lastKey = null;
        toast('Redone');
    }

    // ── operations ───────────────────────────────────────────────
    function commit(options) {
        options = options || {};
        state.issues = D.validate(state.doc);
        refreshSend();
        renderPreview();
        renderBudget();
        renderIssues();
        updateSummaries();
        if (options.save !== false) scheduleSave();
    }

    function toggleBlock(id) {
        if (state.open.has(id)) state.open.delete(id);
        else state.open.add(id);
        const article = root.querySelector('[data-block-id="' + id + '"]');
        const found = findBlock(id);
        if (!article || !found) {
            renderBlocks();
            return;
        }
        const open = state.open.has(id);
        article.classList.toggle('is-open', open);
        const toggle = article.querySelector('.block-toggle');
        if (toggle) toggle.setAttribute('aria-expanded', String(open));
        const caret = article.querySelector('.caret');
        if (caret) caret.textContent = open ? '▾' : '▸';
        let body = article.querySelector(':scope > .block-body');
        if (open && !body) {
            body = h('div', 'block-body');
            body.id = 'body-' + id;
            body.appendChild(BODY[found.block.type](found.block, Number(article.style.getPropertyValue('--depth')) || 0));
            article.appendChild(body);
        } else if (!open && body) {
            body.remove();
        }
    }

    function moveBlock(id, delta) {
        const found = findBlock(id);
        if (!found) return;
        const target = found.index + delta;
        if (target < 0 || target >= found.list.length) return;
        pushHistory('move:' + id + ':' + delta);
        const removed = found.list.splice(found.index, 1)[0];
        found.list.splice(target, 0, removed);
        renderBlocks();
        commit();
    }

    function removeBlock(id) {
        const found = findBlock(id);
        if (!found) return;
        pushHistory('remove:' + id);
        found.list.splice(found.index, 1);
        state.open.delete(id);
        renderBlocks();
        commit();
        toast('Block removed');
    }

    // Bring a block into view, head first.
    //
    // `scrollIntoView` is the obvious call and it is the wrong one: a block
    // head is sticky, so the browser counts it as already visible and scrolls
    // nothing — the owner pressed Add → Embed, the block was added below the
    // fold, and the menu closing was the only thing that moved. This scrolls
    // the block's own head just under the sticky chrome (or centres it when
    // the whole block fits), in whatever element actually scrolls.
    function scrollParentOf(node) {
        let el = node.parentElement;
        while (el) {
            const style = getComputedStyle(el);
            if (/(auto|scroll)/.test(style.overflowY) && el.scrollHeight > el.clientHeight + 2) return el;
            el = el.parentElement;
        }
        return null;
    }

    function revealBlock(blockId) {
        const outer = root.querySelector('[data-block-id="' + blockId + '"]');
        if (!outer) return;
        outer.classList.add('just-added');
        setTimeout(() => outer.classList.remove('just-added'), 1600);
        const scroller = scrollParentOf(outer);
        const read = () => (scroller ? scroller.scrollTop : window.scrollY);
        const move = (behavior, by) => {
            const top = Math.max(0, read() + by);
            if (scroller) scroller.scrollTo({ top: top, behavior: behavior });
            else window.scrollTo({ top: top, behavior: behavior });
        };
        const compute = () => {
            const sticky = parseFloat(getComputedStyle(host).getPropertyValue('--ne-sticky-top')) || 0;
            const view = scroller
                ? { height: scroller.clientHeight, top: scroller.getBoundingClientRect().top }
                : { height: window.innerHeight, top: 0 };
            const rect = outer.getBoundingClientRect();
            const gap = sticky ? Math.max(8, sticky - view.top + 8) : 12;
            const fits = rect.height + gap + 8 <= view.height;
            const target = fits ? Math.max(gap, (view.height - rect.height) / 2) : gap;
            return rect.top - view.top - target;
        };
        const first = compute();
        if (Math.abs(first) < 2) return;
        const before = read();
        move('smooth', first);
        // Smooth scrolling is an animation the browser is allowed to skip
        // (headless engines, reduced motion, a busy tab). The block has to be
        // on screen either way, so check, and jump if nothing moved. The
        // owner's report was exactly this: Add → Embed, and nothing moved.
        setTimeout(() => {
            if (Math.abs(read() - before) > Math.abs(first) / 3) return;
            const again = compute();
            if (Math.abs(again) > 2) move('auto', again);
        }, 340);
    }

    function addBlock(type, parentId) {
        const info = D.BLOCK_TYPES[type] || {};
        if (info.format && info.format !== 'both' && info.format !== state.format) {
            // Never add a block this format cannot carry: say why instead.
            toast(info.label + ' is not available in this format.');
            return null;
        }
        pushHistory('add-block');
        const block = D.makeBlock(type);
        if (type === 'text') block.text = '';
        if (type === 'role_buttons') block.buttons = [];
        if (parentId) {
            const found = findBlock(parentId);
            if (!found) return null;
            found.block.children = found.block.children || [];
            found.block.children.push(block);
            state.open.add(parentId);
        } else {
            state.doc.blocks.push(block);
        }
        // Open it (its fields visible) *and* show it: a new block at the end of
        // a long list otherwise looks exactly like the menu closing.
        state.open.add(block.id);
        renderBlocks();
        commit();
        revealBlock(block.id);
        toast((info.label || 'Block') + ' added — its fields are open');
        return block;
    }

    function addItem(blockId, arrPath, factoryName) {
        const found = findBlock(blockId);
        if (!found) return;
        const factory = FACTORIES[factoryName];
        if (!factory) return;
        const list = getPath(found.block, arrPath);
        if (!Array.isArray(list)) return;
        pushHistory('add-item');
        list.push(factory());
        rerenderBlock(blockId);
        commit();
    }

    function removeItem(blockId, arrPath, index) {
        const found = findBlock(blockId);
        if (!found) return;
        const list = getPath(found.block, arrPath);
        if (!Array.isArray(list)) return;
        pushHistory('remove-item');
        list.splice(index, 1);
        rerenderBlock(blockId);
        commit();
    }

    function moveItem(blockId, arrPath, index, delta) {
        const found = findBlock(blockId);
        if (!found) return;
        const list = getPath(found.block, arrPath);
        const target = index + delta;
        if (!Array.isArray(list) || target < 0 || target >= list.length) return;
        pushHistory('move-item');
        const removed = list.splice(index, 1)[0];
        list.splice(target, 0, removed);
        rerenderBlock(blockId);
        commit();
    }

    // ── server Action Sets manager ───────────────────────────────
    // Same rows, same limits and same API as the old page: name plus up to
    // ten send_message actions of 2000 characters each. Usage counts come
    // from the list endpoint; a set that is still referenced is deleted with
    // force=1 exactly like the old manager does.
    function actionDraftFrom(actions) {
        return (actions || []).map(action => ({
            type: 'send_message',
            message: action.message || '',
            public: action.public === true,
            allowRoleMentions: action.allow_role_mentions === true,
        }));
    }

    function newActionSetDraft() {
        editActionSet(null);
    }

    function editActionSet(set) {
        state.asEditing = set ? set.id : null;
        state.asDraft = {
            name: set ? set.name || '' : '',
            actions: set && (set.actions || []).length
                ? actionDraftFrom(set.actions)
                : [{ type: 'send_message', message: '', public: false, allowRoleMentions: false }],
        };
        $('as-name').value = state.asDraft.name;
        renderAsDraft();
        $('as-status').textContent = set
            ? 'Editing "' + (set.name || 'Action Set') + '"'
            : 'New Action Set';
    }

    function renderAsDraft() {
        const box = $('as-actions');
        if (!box) return;
        box.textContent = '';
        state.asDraft.actions.forEach((action, index) => {
            if (!action.allowRoleMentions) action.allowRoleMentions = false;
            const card = h('div', 'as-action');
            card.dataset.actionIndex = String(index);
            const head = h('div', 'panel-row');
            head.appendChild(h('span', 'hint', 'Action ' + (index + 1)));
            const publicLabel = h('label', 'check-inline');
            const publicBox = document.createElement('input');
            publicBox.type = 'checkbox';
            publicBox.checked = action.public === true;
            publicBox.addEventListener('change', () => { action.public = publicBox.checked; });
            publicLabel.appendChild(publicBox);
            publicLabel.appendChild(document.createTextNode(' Public'));
            head.appendChild(publicLabel);
            const remove = h('button', 'btn ghost small', 'Remove');
            remove.type = 'button';
            remove.dataset.asRemove = String(index);
            remove.addEventListener('click', () => {
                state.asDraft.actions.splice(index, 1);
                if (!state.asDraft.actions.length) {
                    state.asDraft.actions.push({ type: 'send_message', message: '', public: false, allowRoleMentions: false });
                }
                renderAsDraft();
            });
            head.appendChild(remove);
            const area = document.createElement('textarea');
            area.className = 'input';
            area.rows = 3;
            area.maxLength = 2000;
            area.value = action.message || '';
            area.setAttribute('dir', 'auto');
            area.setAttribute('aria-label', 'Action ' + (index + 1) + ' message');
            area.dataset.asMessage = String(index);
            const meta = h('span', 'hint', (action.message || '').length + ' / 2000');
            area.addEventListener('input', () => {
                action.message = area.value;
                meta.textContent = area.value.length + ' / 2000';
                autosize(area);
            });
            card.append(head, area, meta);
            box.appendChild(card);
            autosize(area);
        });
    }

    function renderActionSetsList() {
        const unsaved = unsavedActionSets().length;
        $('as-import').hidden = !unsaved;
        $('as-import').textContent = 'Save ' + unsaved + ' from this draft to the server';
        const list = $('as-list');
        if (!list) return;
        list.textContent = '';
        $('as-note').textContent = state.actionSets.length
            ? state.actionSets.length + ' set' + (state.actionSets.length === 1 ? '' : 's') + ' on this server'
            : (state.asError ? 'Action Sets could not be read' : 'No Action Sets on this server yet.');
        if (state.asError) {
            list.appendChild(h('p', 'hint', 'List not refreshed: ' + state.asError));
        }
        if (!state.actionSets.length) {
            list.appendChild(h('p', 'hint', 'Create one below; every menu option on this server can use it.'));
            return;
        }
        state.actionSets.forEach(set => {
            const row = h('div', 'as-row');
            row.dataset.setId = set.id;
            const name = h('strong', null, set.name || 'Action Set');
            name.title = set.name || '';
            name.setAttribute('dir', 'auto');
            const count = (set.actions || []).length;
            const used = Number(set.in_use_count) || 0;
            const meta = h('span', 'hint',
                count + ' msg' + (count === 1 ? '' : 's') +
                (used ? ' · ' + used + ' live option' + (used === 1 ? '' : 's') : ' · unused'));
            const refs = Array.isArray(set.referencing_message_ids) ? set.referencing_message_ids : [];
            meta.title = used && refs.length
                ? 'Referenced by message ' + refs.join(', ')
                : (used ? 'Live in ' + used + ' option(s)' : 'Not used by any saved message');
            const edit = h('button', 'btn ghost small', 'Edit');
            edit.type = 'button';
            edit.dataset.asEdit = set.id;
            edit.addEventListener('click', () => editActionSet(set));
            const remove = h('button', 'btn ghost small', 'Delete');
            remove.type = 'button';
            remove.dataset.asDelete = set.id;
            remove.addEventListener('click', () => deleteActionSet(set, remove));
            row.append(name, meta, edit, remove);
            list.appendChild(row);
        });
    }

    async function loadActionSets() {
        const status = $('as-status');
        try {
            const data = await apiJson(API + '/action-sets');
            state.actionSets = Array.isArray(data.action_sets) ? data.action_sets : [];
            state.asError = null;
            state.setsKnown = true;
            renderActionSetsList();
            updatePortableBanner();
            return true;
        } catch (error) {
            // Keep whatever rows the dialog already had, and keep the form
            // exactly as typed; say why the list is stale.
            state.asError = apiErrorText(error);
            renderActionSetsList();
            if (status) status.textContent = 'Could not load Action Sets: ' + state.asError;
            return false;
        }
    }

    async function openActionSets() {
        openDialog('actionsets-dialog');
        $('as-status').textContent = '';
        renderActionSetsList();
        editActionSet(null);
        await loadActionSets();
    }

    function collectActionDraft() {
        const name = ($('as-name').value || '').trim();
        if (!name) {
            $('as-status').textContent = 'Name is required.';
            $('as-name').focus();
            return null;
        }
        const actions = state.asDraft.actions.map(action => ({
            type: 'send_message',
            message: action.message || '',
            public: action.public === true,
            allow_role_mentions: action.allowRoleMentions === true,
        }));
        if (!actions.length) {
            $('as-status').textContent = 'Add at least one action.';
            return null;
        }
        for (let i = 0; i < actions.length; i += 1) {
            if (!actions[i].message.trim()) {
                $('as-status').textContent = 'Action ' + (i + 1) + ' has no message.';
                return null;
            }
            if (actions[i].message.length > 2000) {
                $('as-status').textContent = 'Action ' + (i + 1) + ' is over 2000 characters.';
                return null;
            }
        }
        return { name: name, actions: actions };
    }

    async function saveActionSet() {
        const body = collectActionDraft();
        if (!body) return;
        const editing = state.asEditing;
        const button = $('as-save');
        const status = $('as-status');
        button.disabled = true;
        status.textContent = 'Saving…';
        try {
            const url = API + '/action-sets' + (editing ? '/' + encodeURIComponent(editing) : '');
            const data = await apiJson(url, {
                method: editing ? 'PUT' : 'POST',
                body: JSON.stringify(body),
            });
            if (data && data.action_set && data.action_set.id) state.asEditing = data.action_set.id;
            await loadActionSets();
            const saved = state.actionSets.find(set => set.id === state.asEditing);
            editActionSet(saved || null);
            status.textContent = editing ? 'Action Set updated.' : 'Action Set created.';
        } catch (error) {
            status.textContent = 'Save failed: ' + error.message;
        } finally {
            button.disabled = false;
        }
    }

    async function deleteActionSet(set, button) {
        const status = $('as-status');
        // Two taps, no modal: the first only arms the button.
        if (!button.dataset.armed) {
            button.dataset.armed = '1';
            button.textContent = 'Confirm';
            setTimeout(() => {
                if (!button.isConnected) return;
                delete button.dataset.armed;
                button.textContent = 'Delete';
            }, 4000);
            const used = Number(set.in_use_count) || 0;
            status.textContent = used
                ? 'Tap Confirm to delete "' + (set.name || '') + '" and clear ' + used + ' live reference(s).'
                : 'Tap Confirm to delete "' + (set.name || '') + '".';
            return;
        }
        delete button.dataset.armed;
        button.disabled = true;
        status.textContent = 'Deleting…';
        const force = (Number(set.in_use_count) || 0) > 0;
        try {
            await apiJson(API + '/action-sets/' + encodeURIComponent(set.id) + (force ? '?force=1' : ''), {
                method: 'DELETE',
            });
            if (state.asEditing === set.id) state.asEditing = null;
            await loadActionSets();
            if (!state.asEditing) editActionSet(null);
            status.textContent = 'Deleted "' + (set.name || '') + '"' +
                (force ? ' and cleared its references.' : '.');
        } catch (error) {
            status.textContent = 'Delete failed: ' + error.message;
            button.disabled = false;
            button.textContent = 'Delete';
        }
    }

    function addActionDraft() {
        if (state.asDraft.actions.length >= 10) {
            $('as-status').textContent = 'An Action Set holds at most 10 actions.';
            return;
        }
        state.asDraft.actions.push({ type: 'send_message', message: '', public: false, allowRoleMentions: false });
        renderAsDraft();
    }

    // The old page keeps Action Sets server-side and snapshots the ones a
    // template needs. This copies the server's sets into the draft so a menu
    // can point at one; the manager above writes the server rows.
    async function attachGuildActionSets() {
        let data;
        try {
            data = await apiJson(API + '/action-sets');
        } catch (error) {
            toast('Could not load Action Sets: ' + error.message);
            return;
        }
        const guildSets = Array.isArray(data.action_sets) ? data.action_sets : [];
        if (!guildSets.length) {
            toast('This server has no saved Action Sets yet');
            return;
        }
        pushHistory('attach-sets');
        let added = 0;
        guildSets.forEach(set => {
            if (!set || !set.id || state.doc.actionSets.some(existing => existing.id === set.id)) return;
            const actions = (set.actions || [])
                .filter(action => action && action.type === 'send_message')
                .map(action => ({
                    type: 'send_message',
                    message: action.message || '',
                    public: action.public === true,
                    allowRoleMentions: action.allow_role_mentions === true,
                }));
            if (!actions.length) return;
            state.doc.actionSets.push(D.makeActionSet({
                id: set.id,
                name: set.name || 'Action Set',
                actions: actions,
            }));
            added += 1;
        });
        renderBlocks();
        commit();
        toast(added
            ? added + ' server Action Set(s) attached to this draft'
            : 'Every server Action Set is already attached');
    }

    function duplicateBlock(id) {
        const found = findBlock(id);
        if (!found) return;
        pushHistory('duplicate-block');
        const copy = D.cloneDoc(found.block);
        copy.id = D.uid(copy.type);
        walkBlocks([copy], block => { block.id = D.uid(block.type); });
        (copy.fields || []).forEach(item => { item.id = D.uid('field'); });
        (copy.buttons || []).forEach(item => { item.id = D.uid('btn'); });
        (copy.options || []).forEach(item => { item.id = D.uid('opt'); });
        found.list.splice(found.index + 1, 0, copy);
        state.open.add(copy.id);
        renderBlocks();
        commit();
        toast('Block duplicated');
    }

    function duplicateItem(blockId, arrPath, index) {
        const found = findBlock(blockId);
        if (!found) return;
        const list = getPath(found.block, arrPath);
        if (!Array.isArray(list) || !list[index]) return;
        pushHistory('duplicate-item');
        const copy = D.cloneDoc(list[index]);
        copy.id = D.uid('item');
        list.splice(index + 1, 0, copy);
        rerenderBlock(blockId);
        commit();
    }

    function rerenderBlock(blockId) {
        const found = findBlock(blockId);
        if (!found) return;
        state.open.add(blockId);
        const old = root.querySelector('[data-block-id="' + blockId + '"]');
        if (!old) {
            renderBlocks();
            return;
        }
        const depth = Number(old.style.getPropertyValue('--depth')) || 0;
        const fresh = renderBlock(found.block, depth);
        old.replaceWith(fresh);
    }

    // Action Sets live on the document; they are edited from the menu block.
    function addDocItem(blockId, arrPath, factoryName) {
        const factory = FACTORIES[factoryName];
        if (!factory) return;
        const list = getPath(state.doc, arrPath);
        if (!Array.isArray(list)) return;
        pushHistory('add-doc-item');
        list.push(factory());
        rerenderBlock(blockId);
        commit();
    }

    function removeDocItem(blockId, arrPath, index) {
        const list = getPath(state.doc, arrPath);
        if (!Array.isArray(list)) return;
        pushHistory('remove-doc-item');
        list.splice(index, 1);
        rerenderBlock(blockId);
        commit();
    }

    // ── attachments ──────────────────────────────────────────────
    async function addFiles(blockId, fileList) {
        const found = findBlock(blockId);
        if (!found) return;
        const files = Array.prototype.slice.call(fileList);
        const usage = attachmentUsage();
        const rejected = [];
        const accepted = [];
        files.forEach(file => {
            if (usage.count >= MAX_ATTACHMENTS) {
                rejected.push(file.name + ' — ' + MAX_ATTACHMENTS + ' files max');
                return;
            }
            if (file.size > state.limits.fileBytesMax) {
                rejected.push(file.name + ' — over ' + formatBytes(state.limits.fileBytesMax) + ' per file');
                return;
            }
            if (usage.total + file.size > state.limits.totalBytesMax) {
                rejected.push(file.name + ' — would pass the ' + formatBytes(state.limits.totalBytesMax) + ' total');
                return;
            }
            if (found.block.files.some(existing => existing.name === file.name)) {
                rejected.push(file.name + ' — a file with that name is already attached');
                return;
            }
            usage.count += 1;
            usage.total += file.size;
            accepted.push(file);
        });
        if (accepted.length) pushHistory('attach-files');
        accepted.forEach(file => {
            const id = D.uid('asset');
            state.assets.set(id, file);
            found.block.files.push({
                assetId: id,
                name: file.name,
                mime: file.type || 'application/octet-stream',
                size: file.size,
            });
        });
        rebuildUrls();
        rerenderBlock(blockId);
        commit();
        if (accepted.length) await saveNow();
        if (rejected.length) {
            toast('Not attached: ' + rejected.slice(0, 3).join('; ') +
                (rejected.length > 3 ? ' (+' + (rejected.length - 3) + ' more)' : ''));
        } else if (accepted.length) {
            toast(accepted.length + ' file' + (accepted.length === 1 ? '' : 's') + ' attached and saved');
        }
    }

    function rebuildUrls() {
        state.urls.forEach(url => URL.revokeObjectURL(url));
        state.urls.clear();
        state.assets.forEach((blob, id) => {
            if (blob && blob.type && blob.type.indexOf('image/') === 0) {
                state.urls.set(id, URL.createObjectURL(blob));
            }
        });
    }

    function formatBytes(size) {
        if (!size) return '0 B';
        if (size < 1024) return size + ' B';
        if (size < 1024 * 1024) return (size / 1024).toFixed(1) + ' KB';
        return (size / (1024 * 1024)).toFixed(1) + ' MB';
    }

    // ── tabs (phone) ─────────────────────────────────────────────
    function applyTabs(scroll) {
        const preview = state.mobileTab === 'preview';
        $('pane-edit').classList.toggle('is-active', !preview);
        $('pane-preview').classList.toggle('is-active', preview);
        $('tab-edit').setAttribute('aria-selected', String(!preview));
        $('tab-preview').setAttribute('aria-selected', String(preview));
        if (host) host.dataset.pane = state.mobileTab;
        if (scroll) {
            // The pane that just became visible has to lay out before the
            // document is tall enough to scroll to the saved offset,
            // otherwise the browser clamps the restore to 0.
            void host.offsetHeight;
            const y = state.scroll[state.mobileTab] || 0;
            window.requestAnimationFrame(() => {
                window.scrollTo(0, y);
                void host.offsetHeight;
            });
        }
    }

    function setTab(pane) {
        if (pane === state.mobileTab) return;
        state.scroll[state.mobileTab] = window.scrollY;
        state.mobileTab = pane;
        applyTabs(true);
    }

    // ── mode / server / conversion ───────────────────────────────
    async function boot() {
        await loadServerContext();
        fillGuilds();
        fillTargets();
        bindEvents();
        if (state.lockedGuild) {
            // The page is rendered for ONE real guild (server-side, from the
            // session). The fake second server from the prototype is not
            // offered, and the picker is hidden rather than faked.
            state.guildId = String(host.dataset.guildId);
            // One real server: the picker shows it and stays shut.
            $('guild-select').disabled = true;
        } else {
            state.guildId = readPref('guild') || (D.GUILDS()[0] || {}).id || '';
        }
        state.format = readPref('format') === 'v2' ? 'v2' : 'classic';
        $('guild-select').value = state.guildId;
        // Two tabs can be open; listen before the first save can happen.
        openDraftChannel();
        markModeButtons();
        await loadCurrent();
        state.booted = true;
        applyTabs(false);
        renderSave();
    }

    function readPref(key) {
        try {
            return window.localStorage.getItem('nero-proto-' + key);
        } catch (error) {
            return null;
        }
    }

    function writePref(key, value) {
        try {
            window.localStorage.setItem('nero-proto-' + key, value);
        } catch (error) {
            /* private mode: prefs are optional */
        }
    }

    async function loadCurrent() {
        // A different document is about to be on screen; whatever template
        // the previous one was saved as says nothing about this one.
        state.template = { name: '', snapshot: '', at: null, shape: 'wrapped', blocked: false, kept: 0 };
        state.save = { status: 'loading', error: null, at: null };
        state.history = { past: [], future: [], lastKey: null, lastAt: 0 };
        renderHistoryButtons();
        renderSave();
        let loaded = { doc: null, assets: new Map() };
        try {
            loaded = await window.NeroDraft.loadDraft(state.guildId, state.format);
        } catch (error) {
            state.save = { status: 'error', error: 'Draft storage is unavailable (' + (error.message || error) + ').', at: null };
        }
        state.doc = normalizeDoc(loaded.doc) || D.newDocument(state.guildId, state.format);
        state.draftName = loaded.name || 'Draft 1';
        state.assets = loaded.assets || new Map();
        // This draft's template binding comes back with it, so the footer's
        // answer is the same before and after a reload.
        const savedBinding = loaded.template;
        state.template = savedBinding && savedBinding.name && savedBinding.snapshot
            ? {
                name: savedBinding.name,
                snapshot: savedBinding.snapshot,
                at: savedBinding.at || null,
                shape: savedBinding.shape || 'wrapped',
                blocked: !!savedBinding.blocked,
                kept: 0,
            }
            : { name: '', snapshot: '', at: null, shape: 'wrapped', blocked: false, kept: 0 };
        state.open = new Set();
        rebuildUrls();
        renderAddMenu();
        renderBlocks();
        commit({ save: false });
        if (state.save.status !== 'error') {
            state.save = loaded.doc
                ? { status: 'saved', error: null, at: loaded.updatedAt || new Date().toISOString() }
                : { status: 'new', error: null, at: null };
        }
        renderSave();
        renderTargets();
        refreshRestorable();
    }

    // Show the Restore button when a kept copy exists for this draft.
    async function refreshRestorable() {
        try {
            const stored = await window.NeroDraft.loadRestore(state.guildId, state.format);
            state.restorable = stored ? { label: stored.label, at: stored.updatedAt } : null;
        } catch (error) {
            state.restorable = null;
        }
        renderSave();
    }

    function normalizeDoc(doc) {
        if (!doc || typeof doc !== 'object') return null;
        if (!Array.isArray(doc.blocks)) return null;
        if (!Array.isArray(doc.actionSets)) doc.actionSets = [];
        if (!doc.target) doc.target = { channelId: '' };
        doc.format = doc.format === 'v2' ? 'v2' : 'classic';
        return doc;
    }

    // The editor knows one server: the one this page was rendered for. Its
    // roles and channels come from the same two endpoints the old editor
    // calls, with the session cookie the page already has. If they cannot be
    // read, the pickers say so — no demo server is invented to fill them.
    async function loadServerContext() {
        const guildId = state.lockedGuild ? String(host.dataset.guildId || '') : '';
        if (!guildId) return;
        const name = host.dataset.guildName || '';
        let roles = [];
        let channels = [];
        let problem = null;
        try {
            const [rolesResponse, channelsResponse] = await Promise.all([
                fetch('/api/guild/roles', { credentials: 'same-origin', headers: { Accept: 'application/json' }, signal: AbortSignal.timeout(CONTEXT_TIMEOUT) }),
                fetch('/api/guild/channels?threads=1', { credentials: 'same-origin', headers: { Accept: 'application/json' }, signal: AbortSignal.timeout(CONTEXT_TIMEOUT) }),
            ]);
            if (rolesResponse.ok) roles = (await rolesResponse.json()).results || [];
            if (channelsResponse.ok) channels = (await channelsResponse.json()).results || [];
            if (!rolesResponse.ok || !channelsResponse.ok) {
                problem = 'Some of this server\u2019s roles or channels could not be read.';
            }
        } catch (error) {
            problem = 'This server\u2019s roles and channels could not be read \u2014 reload the page.';
        }
        D.setContext([{ id: guildId, name: name, roles: roles, channels: channels }]);
        state.contextProblem = problem;
        return { roles: roles.length, channels: channels.length };
    }

    function fillGuilds() {
        const select = $('guild-select');
        D.GUILDS().forEach(guild => {
            const option = h('option', null, guild.name);
            option.value = guild.id;
            select.appendChild(option);
        });
    }

    function fillTargets() {
        renderTargets();
    }

    function renderTargets() {
        const select = $('target-select');
        if (!select || !state.doc) return;
        select.textContent = '';
        const channels = D.guildById(state.guildId).channels;
        const none = h('option', null, 'Pick a channel or thread');
        none.value = '';
        select.appendChild(none);
        channels.forEach(channel => {
            const option = h('option', null, '#' + channel.name + ' · ' + channel.type);
            option.value = channel.id;
            select.appendChild(option);
        });
        select.value = (state.doc.target && state.doc.target.channelId) || '';
    }

    function markModeButtons() {
        ['classic', 'v2'].forEach(mode => {
            const button = $('mode-' + mode);
            const active = state.format === mode;
            button.setAttribute('aria-selected', String(active));
            button.classList.toggle('is-active', active);
        });
        const copyGroup = $('copy-v2-group');
        if (copyGroup) copyGroup.hidden = state.format !== 'classic';
        renderAddMenu();
        if ($('templates-dialog') && $('templates-dialog').open) templatesNote();
    }

    async function switchFormat(format) {
        if (format === state.format) return;
        await flushSave();
        state.format = format;
        writePref('format', format);
        markModeButtons();
        await loadCurrent();
    }

    async function switchGuild(guildId) {
        if (guildId === state.guildId) return;
        await flushSave();
        state.guildId = guildId;
        writePref('guild', guildId);
        await loadCurrent();
    }


    function openLossDialog() {
        const result = D.classicToV2(state.doc);
        state.pendingV2 = result;
        const lossList = $('loss-list');
        lossList.textContent = '';
        if (!result.losses.length) lossList.appendChild(h('li', null, 'Nothing is dropped: every field survives the move.'));
        result.losses.forEach(loss => lossList.appendChild(h('li', null, loss)));
        const changeList = $('change-list');
        changeList.textContent = '';
        result.changes.forEach(change => changeList.appendChild(h('li', null, change)));
        const budget = h('p', 'hint');
        budget.textContent = 'The new draft uses ' + result.budget.components + ' of 40 components and ' +
            result.budget.textChars + ' of 4000 text characters.';
        lossList.appendChild(budget);
        $('loss-dialog').showModal();
    }

    async function confirmConversion() {
        const pending = state.pendingV2;
        state.pendingV2 = null;
        if (!pending) return;
        await flushSave();
        try {
            await window.NeroDraft.saveDraft(state.guildId, 'v2', pending.doc, state.assets);
        } catch (error) {
            toast('V2 draft could not be saved: ' + (error.message || error));
            return;
        }
        state.format = 'v2';
        writePref('format', 'v2');
        markModeButtons();
        await loadCurrent();
        toast('V2 draft created from Classic — the Classic draft is unchanged');
    }

    // ── floating panels (menus + pickers) ────────────────────────
    // One system for + Add, ⋯, emoji and mention (editor-panel.js owns the
    // geometry). Menus became popovers/sheets like the pickers, so nothing
    // opens a backdrop over the message any more.
    const PANEL_ANCHORS = {
        'add-menu': 'add-btn', 'more-menu': 'more-btn',
        'developer-panel': 'dev-btn', 'problems': 'problems-btn',
    };

    function focusedFieldRect() {
        const el = focusedField();
        return el ? el.getBoundingClientRect() : null;
    }

    function openPanel(id, anchorId, options) {
        options = options || {};
        const el = NP.show(id, {
            anchor: anchorId ? $(anchorId) : null,
            fieldRect: options.fieldRect || focusedFieldRect,
        });
        // The sheet takes the bottom of a phone screen. Move the field being
        // written into the free band above it before anything is inserted.
        const field = focusedField() || (state.caret && state.caret.el);
        if (el && field) {
            requestAnimationFrame(() => { NP.layout(); settleField(field); });
        }
        return el;
    }

    function panelOpen(id) {
        return NP.current() === id;
    }

    function setMenu(id, open) {
        if (open) openPanel(id, PANEL_ANCHORS[id]);
        else if (NP.current() === id) NP.close();
    }

    function closeMenus(exceptId) {
        if (NP.current() && NP.current() !== exceptId) NP.close();
        Object.keys(PANEL_ANCHORS).forEach(id => {
            if (id === exceptId) return;
            const trigger = $(PANEL_ANCHORS[id]);
            if (trigger) trigger.setAttribute('aria-expanded', 'false');
        });
    }

    function openDialog(id) {
        closeMenus();
        NP.close();
        const dialog = $(id);
        if (!dialog) return null;
        if (!dialog.open) dialog.showModal();
        return dialog;
    }

    function closeDialog(id) {
        const dialog = $(id);
        if (dialog && dialog.open) dialog.close();
    }

    // ── HTTP ─────────────────────────────────────────────────────
    // The template-save route is shared with the old editor, whose contract is
    // "store exactly this". The new editor asks for the other contract —
    // normalise, then keep what the replaced row already had — with a header,
    // so an old request can never opt into it by accident.
    const SAVE_HEADERS = { 'X-Nero-Editor': '1' };

    async function apiJson(url, options) {
        options = options || {};
        if (navigator.onLine === false) {
            const offline = new Error('Unavailable offline');
            offline.offline = true;
            throw offline;
        }
        // Caller headers are merged, never substituted: the CSRF token is
        // required on every write and a call that adds one header must not
        // drop it.
        const requestOptions = Object.assign({ credentials: 'same-origin' }, options);
        requestOptions.headers = Object.assign({
            Accept: 'application/json',
            'Content-Type': 'application/json',
            // Same double-submit token the rest of the dashboard sends;
            // the API blueprint rejects any write without it.
            'X-CSRF-Token': window.__CSRF_TOKEN__ || '',
        }, options.headers || {});
        const response = await fetch(url, requestOptions);
        let data = null;
        try {
            data = await response.json();
        } catch (error) {
            data = null;
        }
        if (!response.ok) {
            const error = new Error((data && (data.error || data.message)) || ('HTTP ' + response.status));
            error.status = response.status;
            error.auth = response.status === 401 || response.status === 403;
            throw error;
        }
        return data || {};
    }

    function downloadJson(filename, text) {
        state.downloads = state.downloads || [];
        state.downloads.push({ name: filename, text: text });
        const blob = new Blob([text], { type: 'application/json' });
        const url = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = url;
        link.download = filename;
        link.rel = 'noopener';
        root.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => { try { URL.revokeObjectURL(url); } catch (error) { /* gone */ } }, 3000);
    }

    async function copyText(text) {
        try {
            await navigator.clipboard.writeText(text);
            toast('Copied');
            return true;
        } catch (error) {
            toast('Clipboard is blocked — select the text instead');
            return false;
        }
    }

    // ── Templates (the old page's rows, same endpoints) ──────────
    function templateStatus(text, kind) {
        const node = $('template-status');
        node.textContent = text || '';
        node.className = 'dialog-status' + (kind ? ' ' + kind : '');
    }

    function templatesNote() {
        const note = $('templates-note');
        if (state.format === 'v2') {
            note.textContent = 'V2 drafts are local to this browser. Saving a V2 document ' +
                'would need its own table (or a format column) in embed_templates — ' +
                'this editor does not write V2 rows, so the old page never sees one.';
            $('template-save').disabled = true;
        } else {
            note.textContent = '';
            $('template-save').disabled = false;
        }
    }

    // One place that turns a failed request into a sentence that keeps the
    // writer calm: the text is still here, and what to do next.
    function apiErrorText(error) {
        if (!error) return 'Unknown error';
        if (error.offline) return 'Unavailable offline — your text is still here.';
        if (error.auth) return 'Session expired — sign in again, then retry. Nothing was lost.';
        return error.message || String(error);
    }

    async function refreshTemplates() {
        const select = $('template-select');
        templatesNote();
        state.templatesError = null;
        try {
            const data = await apiJson(API + '/templates');
            state.templates = Array.isArray(data.templates) ? data.templates : [];
        } catch (error) {
            // Keep the list the dialog already showed instead of claiming
            // the server has no templates.
            state.templatesError = apiErrorText(error);
            templateStatus('Could not list templates: ' + state.templatesError, 'error');
        }
        select.textContent = '';
        if (!state.templates.length) {
            const option = h('option', null, state.templatesError ? 'Templates unavailable' : 'No saved templates');
            option.value = '';
            select.appendChild(option);
        }
        state.templates.forEach(name => {
            const option = h('option', null, name);
            option.value = name;
            select.appendChild(option);
        });
        $('template-delete').dataset.armed = '';
        const saveButton = $('template-save');
        if (saveButton) saveButton.dataset.armed = '';
    }

    async function openTemplates() {
        templateStatus('');
        await refreshTemplates();
        // Open on the template this message is saved as, not on whatever
        // sorts first.
        if (state.template.name && state.templates.indexOf(state.template.name) !== -1) {
            const select = $('template-select');
            if (select) select.value = state.template.name;
            const nameField = $('template-name');
            if (nameField) nameField.value = state.template.name;
        }
        await refreshTemplateBackup($('template-select').value);
        openDialog('templates-dialog');
    }

    async function saveTemplate() {
        if (state.format === 'v2') {
            templateStatus('V2 cannot be stored in embed_templates — save it as a local draft or JSON.', 'error');
            return;
        }
        const name = ($('template-name').value || '').trim();
        if (!name) {
            templateStatus('Name the template first.', 'error');
            $('template-name').focus();
            return;
        }
        // A name that belongs to a different template is never replaced on
        // one click: the second click is the confirmation.
        const target = name.toLowerCase();
        const saveButton = $('template-save');
        if (state.templates.indexOf(target) !== -1 && target !== state.template.name &&
            saveButton.dataset.armed !== target) {
            saveButton.dataset.armed = target;
            templateStatus('“' + target + '” already exists — click Save again to replace it.', 'error');
            return;
        }
        saveButton.dataset.armed = '';
        templateStatus('Saving…');
        const result = await writeTemplate(target);
        templateStatus(result.message, result.ok ? 'ok' : 'error');
        if (result.ok) await refreshTemplateBackup(target);
    }

    // ── the copy kept before an overwrite ────────────────────────
    // The database has no history, so the row that is about to be replaced is
    // kept here, in this browser, under the template's name. One copy: the
    // next overwrite replaces it.
    async function refreshTemplateBackup(name) {
        const button = $('template-restore');
        if (!button) return;
        const target = String(name || '').toLowerCase();
        let backup = null;
        if (target) {
            try {
                backup = await window.NeroDraft.loadRowBackup(state.guildId, state.format, target);
            } catch (error) {
                backup = null;
            }
        }
        state.templateBackup = backup ? { name: target, at: backup.at, shape: backup.shape } : null;
        button.dataset.armed = '';
        button.disabled = !backup;
        button.title = backup
            ? 'Put back the copy of “' + target + '” this device kept before its last save.'
            : 'This device keeps a copy of a template from before the next time it is replaced.';
        const note = $('templates-backup-note');
        if (note) {
            note.textContent = backup
                ? 'A copy of “' + target + '” from before its last save is kept in this browser.'
                : '';
            note.hidden = !backup;
        }
    }

    async function restoreTemplateRow() {
        const name = $('template-select').value;
        const button = $('template-restore');
        if (!name || !button || button.disabled) {
            templateStatus('There is no kept copy of that template.', 'error');
            return;
        }
        if (button.dataset.armed !== name) {
            button.dataset.armed = name;
            templateStatus('Click Restore again to put back the kept copy of “' + name + '”.', 'error');
            return;
        }
        button.dataset.armed = '';
        let backup = null;
        try {
            backup = await window.NeroDraft.loadRowBackup(state.guildId, state.format, name);
        } catch (error) {
            backup = null;
        }
        if (!backup) {
            templateStatus('The kept copy is gone.', 'error');
            await refreshTemplateBackup(name);
            return;
        }
        // Keep what is there now, so Restore can be pressed again to go back.
        const current = await fetchRow(name);
        try {
            const body = Object.assign({ name: name }, backup.row);
            if (backup.shape === 'flat') body.flat = true;
            await apiJson(API + '/template/save', {
                method: 'POST', body: JSON.stringify(body), headers: SAVE_HEADERS,
            });
        } catch (error) {
            templateStatus('Not restored: ' + apiErrorText(error), 'error');
            return;
        }
        if (current) {
            await window.NeroDraft.saveRowBackup(state.guildId, state.format, name,
                current.raw, current.shape).catch(() => {});
        } else {
            await window.NeroDraft.removeRowBackup(state.guildId, state.format, name).catch(() => {});
        }
        await refreshTemplates();
        await refreshTemplateBackup(name);
        templateStatus('Put back the kept copy of “' + name + '”.', 'ok');
    }

    // Action Sets that came with a template or JSON but do not exist on this
    // server. /send refuses a menu that points at one.
    function unsavedActionSets() {
        const known = new Set(state.actionSets.map(set => set.id));
        return (state.doc.actionSets || []).filter(set => !known.has(set.id));
    }

    function updatePortableBanner() {
        const sets = (state.doc && state.doc.actionSets) || [];
        if (sets.length && !state.setsAsked) { state.setsAsked = true; loadActionSets(); }
        const count = state.setsKnown ? unsavedActionSets().length : 0;
        $('portable-banner').hidden = !count;
        $('portable-text').textContent = count + ' Action Set(s) in this message are not saved on this server.';
    }

    async function importDraftActionSets(event) {
        const button = event.currentTarget;
        button.disabled = true;
        const remap = new Map();
        try {
            for (const set of unsavedActionSets()) {
                const data = await apiJson(API + '/action-sets', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        name: set.name,
                        actions: (set.actions || []).map(a => ({
                            type: 'send_message', message: a.message || '',
                            public: a.public === true, allow_role_mentions: a.allowRoleMentions === true,
                        })),
                    }),
                });
                remap.set(set.id, data.action_set.id);
            }
        } catch (error) {
            toast('Could not save an Action Set: ' + apiErrorText(error));
        } finally {
            button.disabled = false;
        }
        if (remap.size) {
            pushHistory('import-sets');
            state.doc.actionSets.forEach(set => { if (remap.has(set.id)) set.id = remap.get(set.id); });
            walkBlocks(state.doc.blocks, block => {
                (block.options || []).concat(block.buttons || []).forEach(item => {
                    if (remap.has(item.actionSetId)) item.actionSetId = remap.get(item.actionSetId);
                });
            });
            renderBlocks();
            commit();
        }
        await loadActionSets();
    }

    // The Classic builder keeps its draft in its own database. Read only:
    // nothing here writes to or removes it.
    async function readClassicDraft() {
        try {
            if (indexedDB.databases &&
                !(await indexedDB.databases()).some(db => db.name === 'nero_embedbuilder')) return null;
            const db = await new Promise((resolve, reject) => {
                const request = indexedDB.open('nero_embedbuilder');
                request.onupgradeneeded = () => request.transaction.abort();
                request.onsuccess = () => resolve(request.result);
                request.onerror = () => reject(request.error);
            });
            try {
                if (!db.objectStoreNames.contains('draft')) return null;
                const draft = await new Promise((resolve, reject) => {
                    const request = db.transaction('draft').objectStore('draft').get('composer');
                    request.onsuccess = () => resolve(request.result);
                    request.onerror = () => reject(request.error);
                });
                const filled = draft && (draft.content || ['buttons', 'selectMenus', 'actionSelectMenus', 'attachments']
                    .some(key => (draft[key] || []).length) ||
                    window.EmbedComposer.cleanEmbedsForPayload(draft.embeds || []).length);
                return filled ? draft : null;
            } finally {
                db.close();
            }
        } catch (error) {
            return null;
        }
    }

    async function importClassicDraft() {
        const draft = await readClassicDraft();
        if (!draft) { toast('No Classic draft found in this browser.'); return; }
        const legacy = {
            content: draft.content || '',
            embeds: window.EmbedComposer.cleanEmbedsForPayload(draft.embeds || []),
            buttons: draft.buttons || [],
            select_menus: draft.selectMenus || [],
            action_select_menus: draft.actionSelectMenus || [],
            action_sets: draft.portableActionSets || [],
            panel_config: draft.panelConfig || {},
        };
        const doc = L.fromLegacy(legacy, { guildId: state.guildId }).doc;
        const files = (draft.attachments || []).filter(a => a.blob)
            .map(a => new File([a.blob], a.name, { type: a.type }));
        const block = files.length ? D.makeBlock('attachments', {}) : null;
        if (block) doc.blocks.push(block);
        if (!confirmReplace()) return;
        await adoptDocument(doc, 'Classic draft imported');
        if (block) {
            const depth = state.history.past.length;
            await addFiles(block.id, files);
            state.history.past.length = depth; // one Undo reverts the whole import
            renderHistoryButtons();
        }
    }

    async function loadTemplate() {
        const name = $('template-select').value;
        if (!name) {
            templateStatus('Pick a template first.', 'error');
            return;
        }
        templateStatus('Loading…');
        let data;
        try {
            data = await apiJson(API + '/template/' + encodeURIComponent(name));
        } catch (error) {
            templateStatus('Could not load: ' + apiErrorText(error), 'error');
            return;
        }
        if (!data.template) {
            templateStatus('That template no longer exists.', 'error');
            return;
        }
        const shape = data.legacy_shape === 'flat' ? 'flat' : 'wrapped';
        const result = L.fromLegacy(data.template, {
            guildId: state.guildId, row: data.raw || data.template, shape: shape,
        });
        if (!result.doc) {
            templateStatus(result.error || 'That template could not be read.', 'error');
            return;
        }
        await adoptDocument(result.doc, 'Template “' + name + '” loaded');
        await bindTemplate(name, {
            shape: shape,
            blocked: !!result.report.blocked,
            kept: (result.report.kept || []).length,
        });
        await refreshTemplateBackup(name);
        if (result.report.blocked) {
            templateStatus('Loaded “' + name + '”, but this row cannot be written back exactly (' +
                (result.report.diff.length ? result.report.diff.length + ' difference(s)' : 'unsupported values') +
                '). Save will offer a new template instead of overwriting it.', 'error');
        } else if ((result.report.kept || []).length) {
            templateStatus('Loaded “' + name + '”. ' + result.report.kept.length +
                ' value(s) with no field here are kept unchanged: ' +
                result.report.kept.slice(0, 3).map(k => k.where).join(', '), 'ok');
        } else {
            templateStatus('Loaded “' + name + '”.', 'ok');
        }
        closeDialog('templates-dialog');
    }

    async function deleteTemplate() {
        const button = $('template-delete');
        const name = $('template-select').value;
        if (!name) {
            templateStatus('Nothing to delete.', 'error');
            return;
        }
        if (button.dataset.armed !== name) {
            button.dataset.armed = name;
            templateStatus('Click Delete again to remove “' + name + '”.', 'error');
            return;
        }
        button.dataset.armed = '';
        try {
            await apiJson(API + '/template/' + encodeURIComponent(name), { method: 'DELETE' });
            templateStatus('Deleted “' + name + '”.', 'ok');
            if (state.template.name === name) unbindTemplate();
            await refreshTemplates();
        } catch (error) {
            templateStatus('Not deleted: ' + apiErrorText(error), 'error');
        }
    }

    // Replacing the document is one undo step, always.
    async function adoptDocument(doc, label) {
        await flushSave();
        // One restorable copy of what was on screen before the replace.
        await keepRestorable('before ' + (label || 'import'));
        pushHistory(); // no key: every replace is its own undo step
        if (doc.format !== state.format) {
            state.format = doc.format === 'v2' ? 'v2' : 'classic';
            writePref('format', state.format);
            markModeButtons();
        }
        state.doc = normalizeDoc(doc);
        // The old files stay in memory so Undo can bring them back: the next
        // save drops unreferenced bytes from storage, and stores them again.
        state.open = new Set();
        rebuildUrls();
        renderBlocks();
        renderAddMenu();
        renderTargets();
        commit();
        await saveNow();
        if (label) toast(label);
    }

    // ── JSON bridge ──────────────────────────────────────────────
    function studioJson() {
        // The export is the old page's file format, which always names itself
        // and says when it was written — even when the document came from a
        // row that carried neither.
        return Object.assign(
            { schema_version: 'nero-studio-v1', exported_at: new Date().toISOString() },
            L.toLegacy(state.doc));
    }

    function discordJson() {
        return D.toPayload(state.doc);
    }

    function setJsonTab(tab) {
        state.jsonTab = tab;
        $('json-mode-desc').textContent = {
            import: 'Replace this draft with pasted JSON. Nothing changes until you press Import.',
            studio: 'The whole message as this dashboard stores it.',
            discord: 'The message as the Discord API receives it.',
        }[tab];
        ['import', 'studio', 'discord'].forEach(name => {
            const button = $('json-tab-' + name);
            const pane = $('json-pane-' + name);
            const active = name === tab;
            if (button) button.setAttribute('aria-selected', String(active));
            if (pane) pane.hidden = !active;
        });
        if (tab === 'studio') $('json-studio-box').value = JSON.stringify(studioJson(), null, 2);
        if (tab === 'discord') $('json-discord-box').value = JSON.stringify(discordJson(), null, 2);
    }

    function openJson() {
        openDialog('json-dialog');
        setJsonTab(state.jsonTab || 'import');
    }

    function checkJsonInput() {
        const line = $('json-status');
        const text = $('json-input').value.trim();
        const result = text ? L.importText(text, { guildId: state.guildId }) : null;
        line.className = 'dialog-status' + (result ? (result.ok ? ' ok' : ' error') : '');
        if (!result) { line.textContent = ''; return; }
        if (!result.ok) { line.textContent = 'Cannot import: ' + result.error; return; }
        // The same figures Classic's summary gives, plus what would block Send.
        const payload = D.toPayload(result.doc);
        const legacy = result.doc.format === 'v2' ? {} : L.toSendPayload(result.doc);
        const embeds = payload.embeds || [];
        const size = key => (legacy[key] || []).length;
        const problems = D.validate(result.doc).filter(issue => issue.severity === 'error');
        line.textContent = ['Ready · ' + result.label,
            'Embeds: ' + embeds.length,
            'Fields: ' + embeds.reduce((sum, e) => sum + (e.fields || []).length, 0),
            'Buttons: ' + size('buttons'),
            'Role menus: ' + size('select_menus'),
            'Action menus: ' + size('action_select_menus'),
            problems.length ? problems.length + ' problem(s): ' + problems[0].message : '',
        ].filter(Boolean).join(' · ');
    }

    function renderJsonReport(report, heading, warnings) {
        const box = $('json-report');
        box.textContent = '';
        if (!report) return;
        const title = h('p', 'report-title', heading || 'Import report');
        box.appendChild(title);
        const mappedCount = (report.mapped || []).length;
        box.appendChild(h('p', 'report-ok', mappedCount + ' part(s) imported.'));
        (warnings || []).forEach(line => box.appendChild(h('p', 'report-warn', line)));
        const problems = (report.unmapped || []);
        const keptList = (report.kept || []);
        if (!problems.length && !keptList.length) {
            if (mappedCount) box.appendChild(h('p', null, 'Everything in the document mapped onto an editor field.'));
            return;
        }
        if (problems.length) {
            box.appendChild(h('p', 'report-warn',
                problems.length + ' value(s) could not be mapped — nothing was dropped silently:'));
            const list = h('ul');
            problems.slice(0, 40).forEach(item => {
                list.appendChild(h('li', null, item.where + ' — ' + item.why));
            });
            box.appendChild(list);
        }
        if (keptList.length) {
            // These have no input in the editor, and they are not lost: a save
            // writes them back exactly as they arrived.
            box.appendChild(h('p', null,
                keptList.length + ' value(s) with no field here are kept unchanged on save:'));
            const keptUl = h('ul', 'report-kept');
            keptList.slice(0, 40).forEach(item => {
                keptUl.appendChild(h('li', null, item.where));
            });
            box.appendChild(keptUl);
        }
    }

    // A rejected import leaves the draft, the open dialog and the pasted text
    // exactly as they were, and says why. Only a document with content is adopted.
    // An import replaces the whole draft. Anything but blank text blocks is work
    // worth asking about, including blocks that are still half filled.
    function confirmReplace() {
        const empty = state.doc.blocks.every(b => b.type === 'text' && !String(b.text || '').trim());
        return empty || window.confirm('Replace the current draft with this import? You can undo it.');
    }

    async function importJsonText(text) {
        const result = L.importText(text, { guildId: state.guildId });
        if (!result.ok) {
            renderJsonReport(null);
            const box = $('json-report');
            box.appendChild(h('p', 'report-warn', result.error));
            const problems = (result.report && result.report.unmapped) || [];
            if (problems.length) {
                const list = h('ul');
                problems.slice(0, 20).forEach(item => list.appendChild(h('li', null, item.where + ' — ' + item.why)));
                box.appendChild(list);
            }
            box.appendChild(h('p', null, 'Your draft was not changed.'));
            return;
        }
        if (!confirmReplace()) return;
        const count = result.doc.blocks.length;
        await adoptDocument(result.doc, 'Imported ' + result.label + ' (' + count + ' block' + (count === 1 ? '' : 's') + ')');
        renderJsonReport(result.report, 'Import: ' + result.label, result.warnings);
        const clean = !result.warnings.length && !(result.report.unmapped || []).length &&
            !(result.report.kept || []).length;
        if (clean) closeDialog('json-dialog');
    }

    function jsonUploadFile(file) {
        const reader = new FileReader();
        reader.onload = () => {
            $('json-input').value = String(reader.result || '');
            importJsonText($('json-input').value);
        };
        reader.onerror = () => toast('That file could not be read');
        reader.readAsText(file);
    }

    function formatJsonBox() {
        const box = $('json-input');
        const parsed = L.parse(box.value);
        if (!parsed.ok) {
            renderJsonReport(null);
            $('json-report').appendChild(h('p', 'report-warn', parsed.error));
            return;
        }
        box.value = JSON.stringify(parsed.value, null, 2);
    }

    // ── Developer ────────────────────────────────────────────────
    function openDeveloper() {
        const payload = D.toPayload(state.doc);
        $('payload-json').textContent = JSON.stringify(payload, null, 2);
        const budget = state.format === 'v2' ? D.v2Budget(payload) : null;
        $('payload-meta').textContent = budget
            ? budget.components + ' / 40 components · ' + budget.textChars + ' / 4000 text characters'
            : (payload.embeds || []).length + ' embeds · ' + (payload.components || []).length + ' action rows';
        openDialog('developer-dialog');
    }

    // ── writing mode, caret visibility, autosize ─────────────────
    function isTextField(el) {
        if (!el) return false;
        if (el.tagName === 'TEXTAREA') return true;
        if (el.tagName !== 'INPUT') return false;
        return ['text', 'url', ''].includes(el.type);
    }

    function focusedField() {
        const live = root.activeElement;
        if (fieldInBlocks(live)) return live;
        const el = state.focused;
        if (!el || !root.contains(el) || !isTextField(el)) return null;
        return el;
    }

    // Only the message body is an insert target. The pickers have their own
    // search boxes and the Action Sets dialog its own textareas; typing in
    // those must never capture the caret.
    function fieldInBlocks(el) {
        const blocks = $('blocks');
        return !!(el && blocks && blocks.contains(el) && isTextField(el));
    }

    // The field a snippet belongs to: the focused one, or the last one the
    // caret sat in. Picking an emoji moves focus to a button, not the intent.
    function caretField() {
        const live = root.activeElement;
        if (fieldInBlocks(live)) return live;
        const saved = state.caret && state.caret.el;
        if (saved && fieldInBlocks(saved)) return saved;
        return focusedField();
    }

    function rememberCaret(el) {
        if (!fieldInBlocks(el)) return;
        let start = null;
        let end = null;
        try {
            start = el.selectionStart;
            end = el.selectionEnd;
        } catch (error) {
            /* input type without selection support */
        }
        state.caret = { el: el, start: start, end: end };
    }

    function caretRange(el) {
        const value = el.value || '';
        const live = root.activeElement === el;
        const saved = state.caret && state.caret.el === el ? state.caret : null;
        let start = live ? el.selectionStart : (saved ? saved.start : null);
        let end = live ? el.selectionEnd : (saved ? saved.end : null);
        if (typeof start !== 'number') start = value.length;
        if (typeof end !== 'number') end = start;
        return {
            start: Math.min(start, value.length),
            end: Math.min(Math.max(end, start), value.length),
        };
    }

    // Grows a textarea with its content so short and medium messages never
    // scroll inside the field.
    function autosize(el) {
        if (!el || el.tagName !== 'TEXTAREA' || !root.contains(el)) return;
        el.style.height = 'auto';
        const cap = Math.max(140, Math.round(window.innerHeight * 0.6));
        const wanted = Math.max(el.scrollHeight + 2, 68);
        el.style.height = Math.min(wanted, cap) + 'px';
        el.style.overflowY = wanted > cap ? 'auto' : 'hidden';
    }

    function autosizeAll() {
        root.querySelectorAll('#blocks textarea').forEach(autosize);
    }

    // Where the caret line actually is, measured with an invisible mirror so
    // it works for wrapped Arabic too.
    function fieldCaretRect(el, offset) {
        const rect = el.getBoundingClientRect();
        if (!rect.width) {
            return { top: rect.top, bottom: rect.bottom, left: rect.left, right: rect.right };
        }
        const style = getComputedStyle(el);
        const value = el.value || '';
        const at = typeof offset === 'number' ? Math.max(0, Math.min(offset, value.length)) : value.length;
        const mirror = document.createElement('div');
        mirror.setAttribute('aria-hidden', 'true');
        mirror.style.cssText = 'position:fixed;left:0;top:0;visibility:hidden;pointer-events:none;' +
            'white-space:pre-wrap;overflow-wrap:break-word;word-break:break-word;box-sizing:border-box;' +
            'width:' + rect.width + 'px;font:' + style.font + ';letter-spacing:' + style.letterSpacing +
            ';line-height:' + style.lineHeight + ';padding:' + style.padding + ';border:' + style.border + ';';
        mirror.dir = style.direction || 'auto';
        mirror.textContent = value.slice(0, at);
        const marker = document.createElement('span');
        marker.textContent = '\u200b';
        mirror.appendChild(marker);
        document.body.appendChild(mirror);
        const mirrorRect = mirror.getBoundingClientRect();
        const markerRect = marker.getBoundingClientRect();
        document.body.removeChild(mirror);
        const lineHeight = parseFloat(style.lineHeight) || 20;
        const top = rect.top + (markerRect.top - mirrorRect.top) - el.scrollTop;
        return { top: top, bottom: top + lineHeight, left: rect.left, right: rect.right, lineHeight: lineHeight };
    }

    function panelHeight() {
        const css = getComputedStyle(host);
        const sheet = parseFloat(css.getPropertyValue('--ne-sheet-h')) || 0;
        const pop = parseFloat(css.getPropertyValue('--ne-panel-h')) || 0;
        return NP.isPhone() ? sheet : 0;
    }

    // Nothing pinned to the top of the screen may sit on the caret either.
    function topGuard() {
        let guard = 10;
        const header = root.querySelector('.app-header');
        if (header) {
            const cs = getComputedStyle(header);
            if (cs.display !== 'none' && cs.visibility !== 'hidden') {
                guard = Math.max(guard, Math.round(header.getBoundingClientRect().bottom) + 6);
            }
        }
        const bar = root.querySelector('.format-bar');
        if (bar && !state.writing) {
            const cs = getComputedStyle(bar);
            if (cs.display !== 'none' && cs.position !== 'fixed') {
                guard = Math.max(guard, Math.round(bar.getBoundingClientRect().bottom) + 6);
            }
        }
        return guard;
    }

    // How much of the bottom of the screen is covered by chrome that stays put:
    // the status bar, the writing toolbar, the open sheet.
    function bottomReserve() {
        let reserve = 0;
        ['.statusbar', '.format-bar'].forEach(selector => {
            const node = root.querySelector(selector);
            if (!node) return;
            const cs = getComputedStyle(node);
            if (cs.display === 'none' || cs.visibility === 'hidden') return;
            if (cs.position !== 'fixed' && cs.position !== 'sticky') return;
            reserve = Math.max(reserve, window.innerHeight - Math.round(node.getBoundingClientRect().top));
        });
        return reserve;
    }

    // Scroll only as far as needed to keep the field and its caret clear of
    // every fixed bar and of the open panel.
    function keepFieldVisible(el, offset) {
        if (!el) return;
        let line = null;
        try {
            line = fieldCaretRect(el, typeof offset === 'number' ? offset : (el.value || '').length);
        } catch (error) {
            line = el.getBoundingClientRect();
        }
        const box = el.getBoundingClientRect();
        const toolbar = (state.writing && !(NP && NP.current())) ? 56 : 0;
        const reserve = Math.max(bottomReserve(), panelHeight() + toolbar);
        const room = window.innerHeight - reserve - 10;
        const guard = topGuard();
        if (box.height <= room - guard && box.bottom > room) {
            window.scrollBy(0, Math.ceil(box.bottom - room));
        } else if (line.bottom > room) {
            window.scrollBy(0, Math.ceil(line.bottom - room));
        } else if (box.top < guard) {
            window.scrollBy(0, Math.floor(box.top - guard));
        } else if (line.top < guard) {
            window.scrollBy(0, Math.floor(line.top - guard));
        }
        layoutWritingCount();
    }

    function layoutWritingCount() {
        const badge = $('writing-count');
        if (!badge) return;
        const el = state.writing ? caretField() : null;
        if (!el) {
            badge.hidden = true;
            return;
        }
        // A block textarea already prints its own "56 / 2000" under the field;
        // floating a second one over the block header is only clutter.
        const block = el.closest ? el.closest('.block') : null;
        const own = block ? block.querySelector('[data-counter-for]') : null;
        if (own && own.textContent.trim()) {
            badge.hidden = true;
            return;
        }
        const value = el.value || '';
        const limit = el.maxLength > 0 ? el.maxLength : 2000;
        badge.textContent = value.length + ' / ' + limit;
        badge.classList.toggle('over', limit > 0 && value.length > limit);
        const rect = el.getBoundingClientRect();
        const width = badge.offsetWidth || 64;
        const left = Math.max(6, Math.min(rect.right - width, window.innerWidth - width - 6));
        const above = rect.top - 24;
        badge.hidden = false;
        badge.style.left = Math.round(left) + 'px';
        badge.style.top = Math.round(above > 4 ? above : rect.top + 4) + 'px';
    }

    // Layout moves in more than one frame (chrome hides, the sheet measures,
    // the toolbar steps aside), so the scroll is settled over a few passes
    // instead of hoping one is enough.
    function settleField(el) {
        if (!el) return;
        let pass = 0;
        const step = () => {
            keepFieldVisible(el);
            pass += 1;
            if (pass < 3) requestAnimationFrame(step);
        };
        requestAnimationFrame(step);
        setTimeout(() => keepFieldVisible(el), 280);
    }

    function enterWriting(el) {
        if (!NP.isPhone() || state.writing) return;
        const before = el.getBoundingClientRect().top;
        state.writing = true;
        host.dataset.writing = '1';
        layoutWritingCount();
        requestAnimationFrame(() => {
            const after = el.getBoundingClientRect().top;
            if (Math.abs(after - before) > 1) window.scrollBy(0, Math.round(after - before));
            settleField(el);
        });
    }

    function exitWriting() {
        if (!state.writing) return;
        const el = caretField();
        const before = el ? el.getBoundingClientRect().top : 0;
        state.writing = false;
        delete host.dataset.writing;
        const badge = $('writing-count');
        if (badge) badge.hidden = true;
        requestAnimationFrame(() => {
            if (!el) return;
            const after = el.getBoundingClientRect().top;
            if (Math.abs(after - before) > 1) window.scrollBy(0, Math.round(after - before));
        });
    }

    // Writing mode ends when the writing session does: a dialog opened, or the
    // owner tapped something that is not the field, the toolbar or a picker.
    function keepsWriting(el) {
        if (!el || !root.contains(el)) return false;
        if (fieldInBlocks(el)) return true;
        if (!el.closest) return false;
        return !!(el.closest('.format-bar') || el.closest('[data-panel]') || el.closest('.app-header')
            || el.closest('.mobile-tabs') || el.closest('.statusbar'));
    }

    function maybeExitWriting() {
        if (!state.writing) return;
        if (root.querySelector('dialog[open]')) { exitWriting(); return; }
        if (keepsWriting(root.activeElement)) return;
        if (NP.current()) return;      // a picker is open: stay in writing layout
        exitWriting();
    }

    function onCaretMove(event) {
        const el = event.target;
        if (!fieldInBlocks(el)) return;
        rememberCaret(el);
        if (state.writing) layoutWritingCount();
    }

    // ── formatting, mentions, emoji ──────────────────────────────
    function insertSnippet(text, selectFrom, selectTo) {
        const el = caretField();
        if (!el) {
            toast('Open a block and put the cursor in a text field first');
            return false;
        }
        const value = el.value || '';
        const range = caretRange(el);
        el.value = value.slice(0, range.start) + text + value.slice(range.end);
        el.dispatchEvent(new Event('input', { bubbles: true }));
        try {
            el.focus({ preventScroll: true });
        } catch (error) {
            el.focus();
        }
        const from = range.start + (selectFrom === undefined ? text.length : selectFrom);
        const to = range.start + (selectTo === undefined ? text.length : selectTo);
        try {
            el.setSelectionRange(from, to);
        } catch (error) {
            /* input type without selection support */
        }
        rememberCaret(el);
        autosize(el);
        settleField(el);
        return true;
    }

    function applyFormat(kind) {
        const markers = FORMATS[kind];
        if (!markers) return;
        const el = caretField();
        if (!el) {
            toast('Open a block and put the cursor in a text field first');
            return;
        }
        const range = caretRange(el);
        const selected = (el.value || '').slice(range.start, range.end);
        const open = markers[0];
        const close = markers[1];
        insertSnippet(open + selected + close,
            open.length, open.length + selected.length);
    }

    async function openMention() {
        if (panelOpen('mention-panel')) { NP.close(); return; }
        const panel = openPanel('mention-panel', 'insert-mention');
        if (!panel) return;
        $('mention-status').textContent = '';
        const channelSelect = $('mention-channel');
        const roleSelect = $('mention-role');
        if (!channelSelect.options.length) {
            try {
                const data = await apiJson('/api/guild/channels');
                (data.results || []).forEach(channel => {
                    if (channel.raw_type === 4) return;
                    const option = h('option', null, '#' + channel.name);
                    option.value = channel.id;
                    channelSelect.appendChild(option);
                });
            } catch (error) {
                $('mention-status').textContent = 'Channels unavailable: ' + error.message;
            }
            if (!channelSelect.options.length) {
                D.guildById(state.guildId).channels.forEach(channel => {
                    const option = h('option', null, '#' + channel.name + ' (preview)');
                    option.value = channel.id;
                    channelSelect.appendChild(option);
                });
            }
        }
        if (!roleSelect.options.length) {
            try {
                const data = await apiJson('/api/guild/roles');
                (data.results || []).forEach(role => {
                    const option = h('option', null, role.name);
                    option.value = role.id;
                    roleSelect.appendChild(option);
                });
            } catch (error) {
                $('mention-status').textContent = 'Roles unavailable: ' + error.message;
            }
            if (!roleSelect.options.length) {
                D.guildById(state.guildId).roles.forEach(role => {
                    const option = h('option', null, role.name + ' (preview)');
                    option.value = role.id;
                    roleSelect.appendChild(option);
                });
            }
        }
        NP.layout();
    }

    function mentionInsert(kind) {
        let text = null;
        if (kind === 'everyone') text = '@everyone';
        else if (kind === 'here') text = '@here';
        else if (kind === 'channel') {
            const id = $('mention-channel').value;
            if (!id) {
                $('mention-status').textContent = 'No channel to mention.';
                return;
            }
            text = '<#' + id + '>';
        } else if (kind === 'role') {
            const id = $('mention-role').value;
            if (!id) {
                $('mention-status').textContent = 'No role to mention.';
                return;
            }
            text = '<@&' + id + '>';
        } else {
            const id = ($('mention-user').value || '').trim();
            if (!/^\d{5,25}$/.test(id)) {
                $('mention-status').textContent = 'That is not a user ID.';
                return;
            }
            text = '<@' + id + '>';
        }
        if (insertSnippet(text)) NP.close();
    }

    const FREQUENT_KEY = 'nero_eb_freq_emoji'; // Classic's key, so its list carries over

    function frequentEmoji() {
        try {
            const list = JSON.parse(localStorage.getItem(FREQUENT_KEY) || '[]');
            return Array.isArray(list) ? list.filter(item => item && item.token) : [];
        } catch (error) {
            return [];
        }
    }

    function bumpEmoji(button) {
        const token = button.dataset.emoji;
        const img = button.querySelector('img');
        const list = frequentEmoji();
        const found = list.find(item => item.token === token);
        if (found) found.count += 1;
        else list.push(img ? { token, img: img.getAttribute('src'), name: button.title, count: 1 }
            : { token, char: token, name: '', count: 1 });
        list.sort((a, b) => b.count - a.count);
        try { localStorage.setItem(FREQUENT_KEY, JSON.stringify(list.slice(0, 16))); } catch (error) { /* full or blocked */ }
    }

    function showEmojiHover(button) {
        const bar = $('emoji-hover');
        bar.textContent = '';
        if (!button) { bar.textContent = 'Pick an emoji…'; return; }
        const img = button.querySelector('img');
        if (img) {
            const big = img.cloneNode();
            big.className = 'emoji-hover-img';
            bar.append(big, h('span', null, ':' + button.title.replace(/:/g, '') + ':'));
        } else {
            bar.appendChild(h('span', 'emoji-hover-char', button.dataset.emoji));
        }
    }

    function renderEmojiGrid(filter) {
        const grid = $('emoji-grid');
        grid.textContent = '';
        const needle = String(filter || '').trim().toLowerCase();
        const add = (label, insert, keywords, imageUrl) => {
            if (needle && (label + ' ' + keywords + ' ' + insert).toLowerCase().indexOf(needle) === -1) return;
            const button = h('button');
            button.type = 'button';
            button.setAttribute('role', 'option');
            button.dataset.emoji = insert;
            button.title = label;
            button.setAttribute('aria-label', label);
            if (imageUrl) {
                const img = document.createElement('img');
                img.src = imageUrl;
                img.alt = '';
                button.appendChild(img);
            } else {
                button.textContent = insert;
            }
            grid.appendChild(button);
        };
        if (!needle) {
            frequentEmoji().forEach(item => add(item.name || item.token, item.token, 'frequently used', item.img));
        }
        UNICODE_EMOJI.forEach(entry => add(entry[0], entry[0], entry[1]));
        (state.customEmoji || []).forEach(emoji => {
            const markdown = '<' + (emoji.animated ? 'a' : '') + ':' + emoji.name + ':' + emoji.id + '>';
            const url = 'https://cdn.discordapp.com/emojis/' + emoji.id + '.' + (emoji.animated ? 'gif' : 'png');
            add(':' + emoji.name + ':', markdown, emoji.source + ' ' + emoji.name, url);
        });
    }

    async function importEmoji() {
        const raw = $('emoji-raw').value.trim();
        if (!raw) { $('emoji-status').textContent = 'Paste an emoji ID or <:name:id> first.'; return; }
        const button = $('emoji-raw-import');
        button.disabled = true;
        try {
            const data = await apiJson('/api/app-emojis/import', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ raw: raw }),
            });
            state.customEmoji = null; // reload on next open so it is listed
            insertSnippet('<' + (data.animated ? 'a' : '') + ':' + data.name + ':' + data.id + '>');
            $('emoji-raw').value = '';
            $('emoji-status').textContent = 'Imported and inserted.';
        } catch (error) {
            $('emoji-status').textContent = 'Not imported: ' + apiErrorText(error);
        } finally {
            button.disabled = false;
        }
    }

    async function showExternalEmoji() {
        const button = $('emoji-external');
        button.disabled = true;
        try {
            const data = await apiJson('/api/guild/emojis/external');
            const extra = [];
            (data.servers || []).forEach(server => (server.emojis || []).forEach(e => extra.push({
                id: e.id, name: e.name, animated: !!e.animated, source: server.guild_name,
            })));
            const have = new Set((state.customEmoji || []).map(e => e.id));
            state.customEmoji = (state.customEmoji || []).concat(extra.filter(e => e.id && e.name && !have.has(e.id)));
            renderEmojiGrid($('emoji-search').value);
            $('emoji-status').textContent = extra.length ? '' : 'No emoji from other servers.';
        } catch (error) {
            $('emoji-status').textContent = 'Could not load: ' + apiErrorText(error);
        } finally {
            button.disabled = false;
        }
    }

    async function openEmoji() {
        if (panelOpen('emoji-panel')) { NP.close(); return; }
        const panel = openPanel('emoji-panel', 'insert-emoji');
        if (!panel) return;
        $('emoji-search').value = '';
        $('emoji-status').textContent = '';
        $('emoji-raw').value = '';
        renderEmojiGrid('');
        NP.layout();
        // Never raise the keyboard just to search emoji on a phone: the field
        // being written stays focused and visible.
        if (!NP.isPhone()) $('emoji-search').focus();
        if (state.customEmoji) return;
        const status = $('emoji-status');
        status.textContent = 'Loading server emoji…';
        try {
            const [guild, app] = await Promise.all([
                apiJson('/api/guild/emojis').catch(() => ({ results: [] })),
                apiJson('/api/app-emojis').catch(() => ({ results: [] })),
            ]);
            state.customEmoji = []
                .concat((guild.results || []).map(e => ({
                    id: e.id, name: e.name, animated: !!e.animated, source: 'Server',
                })))
                .concat((app.results || []).map(e => ({
                    id: e.id, name: e.name, animated: !!e.animated, source: 'App',
                })))
                .filter(e => e.id && e.name);
        } catch (error) {
            state.customEmoji = [];
        }
        renderEmojiGrid($('emoji-search').value);
        status.textContent = state.customEmoji.length ? '' :
            'No custom emoji available — paste an emoji ID below.';
    }

    function resetDraft() {
        const now = Date.now();
        if (!state.resetArmed || now - state.resetArmed > 4000) {
            state.resetArmed = now;
            toast('Click “Reset this draft” again to clear every block');
            return;
        }
        state.resetArmed = 0;
        keepRestorable('before Reset').catch(() => {});
        pushHistory('reset');
        state.doc = D.newDocument(state.guildId, state.format);
        state.open = new Set();
        rebuildUrls();
        renderBlocks();
        renderAddMenu();
        commit();
    }

    // ── events ───────────────────────────────────────────────────
    function onFieldInput(event) {
        const target = event.target;
        if (!target.dataset || !target.dataset.path) return;
        // Text fields already commit on `input`. Their `change` (fired when
        // the field loses focus) would re-render the block list and the
        // preview mid-click, which used to swallow the tap that opened a
        // select in the preview: the press landed, the element was gone
        // before mouseup, and no click event followed.
        if (event.type === 'change' &&
            (target.tagName === 'TEXTAREA' || target.tagName === 'INPUT')) return;
        let path;
        try {
            path = JSON.parse(target.dataset.path);
        } catch (error) {
            return;
        }
        const docScoped = target.dataset.kind === 'doc' || target.dataset.kind === 'checkbox-doc';
        let value;
        if (target.type === 'checkbox') value = target.checked;
        else if (target.dataset.kind === 'number') value = target.value === '' ? 0 : Number(target.value);
        else value = target.value;

        if (docScoped) {
            setPath(state.doc, path, value);
        } else {
            const found = findBlock(target.dataset.id);
            if (!found) return;
            setPath(found.block, path, value);
            if (path.length >= 2 && path[0] === 'buttons' && path[2]) {
                // Keep the mock labels in step with the selected ids so the
                // preview can show a readable name without a role lookup API.
                const button = found.block.buttons[path[1]];
                if (button && path[2] === 'roleId') {
                    const role = D.guildById(state.guildId).roles.find(r => r.id === value);
                    button.roleName = role ? role.name : '';
                }
                if (button && path[2] === 'requiredRoleId') {
                    const role = D.guildById(state.guildId).roles.find(r => r.id === value);
                    button.requiredRoleName = role ? role.name : '';
                    button.boosterOnly = button.boosterOnly;
                }
            }
            if (path.length >= 2 && path[0] === 'options' && path[2] === 'roleId') {
                const option = found.block.options[path[1]];
                const role = D.guildById(state.guildId).roles.find(r => r.id === value);
                if (option) option.roleName = role ? role.name : '';
            }
        }
        rememberCaret(target);
        autosize(target);
        if (state.writing) layoutWritingCount();
        commit();
        // The fields under the choice changed, so that one block is redrawn.
        // Everything else keeps its DOM (and its focus).
        if (path && path[0] === 'buttons' && path[path.length - 1] === 'does') {
            rerenderBlock(target.dataset.id);
        }
    }

    function onClick(event) {
        const button = event.target.closest('[data-action]');
        if (!button) return;
        const action = button.dataset.action;
        const id = button.dataset.id;
        const arr = button.dataset.arr ? JSON.parse(button.dataset.arr) : null;
        switch (action) {
            case 'toggle':
                toggleBlock(id);
                break;
            case 'move-up':
                moveBlock(id, -1);
                break;
            case 'move-down':
                moveBlock(id, 1);
                break;
            case 'remove-block':
                removeBlock(id);
                break;
            case 'duplicate-block':
                duplicateBlock(id);
                break;
            case 'attach-guild-sets':
                attachGuildActionSets();
                break;
            case 'duplicate-item':
                duplicateItem(id, arr, Number(button.dataset.index));
                break;
            case 'undo':
                undo();
                break;
            case 'redo':
                redo();
                break;
            case 'add-block':
                setMenu('add-menu', false);
                addBlock(button.dataset.type, null);
                break;
            case 'add-inside': {
                const select = $('add-inside-' + id);
                addBlock(select.value, id);
                break;
            }
            case 'add-item':
                addItem(id, arr, button.dataset.factory);
                break;
            case 'remove-item':
                removeItem(id, arr, Number(button.dataset.index));
                break;
            case 'move-item':
                moveItem(id, arr, Number(button.dataset.index), Number(button.dataset.dir));
                break;
            case 'add-doc-item':
                addDocItem(id, arr, button.dataset.factory);
                break;
            case 'remove-doc-item':
                removeDocItem(id, arr, Number(button.dataset.index));
                break;
            case 'pick-files': {
                const input = root.querySelector('[data-file-input-for="' + id + '"]');
                if (input) input.click();
                break;
            }
            case 'save-template':
                saveFromBar();
                break;
            case 'problems': {
                const open = panelOpen('problems');
                if (open) NP.close();
                else openPanel('problems', 'problems-btn');
                const strip = $('problems-btn');
                if (strip) strip.setAttribute('aria-expanded', String(!open));
                break;
            }
            case 'open-draft': {
                const row = button.closest('.draft-row');
                const label = row ? row.querySelector('[data-role="draft-name"]') : null;
                switchDraft(id, label ? label.textContent : '');
                break;
            }
            case 'delete-draft':
                deleteDraftRow(button);
                break;
            case 'goto-block': {
                if (panelOpen('problems')) NP.close();
                state.open.add(id);
                renderBlocks();
                const node = root.querySelector('[data-block-id="' + id + '"]');
                if (node) node.scrollIntoView({ block: 'center' });
                const area = root.querySelector('[data-block-id="' + id + '"] .block-body');
                if (area) area.scrollIntoView({ block: 'center' });
                break;
            }
            case 'toggle-item': {
                const itemBody = button.parentElement.querySelector('.item-body');
                if (itemBody) itemBody.hidden = !itemBody.hidden;
                const caret = button.querySelector('.caret');
                if (caret) caret.textContent = itemBody && itemBody.hidden ? '▸' : '▾';
                break;
            }
        }
    }

    function bindEvents() {
        listen(root, 'focusin', event => {
            const target = event.target;
            if (!target || (target.tagName !== 'TEXTAREA' && target.tagName !== 'INPUT')) return;
            // A dialog has its own inputs (search, template name…). Typing
            // there must not steal the "where does this insert go" target.
            const blocks = $('blocks');
            if (!blocks || !blocks.contains(target)) return;
            state.focused = target;
            rememberCaret(target);
            enterWriting(target);
        });

        // the caret moves without an input event (arrows, taps, selection)
        ['keyup', 'mouseup', 'select', 'click'].forEach(type => {
            listen($('blocks'), type, onCaretMove);
        });
        listen(document, 'selectionchange', () => {
            const el = root && root.activeElement;
            if (fieldInBlocks(el)) {
                rememberCaret(el);
                if (state.writing) layoutWritingCount();
            }
        });
        listen(root, 'focusout', event => {
            const next = event.relatedTarget;
            if (next && root.contains(next) && keepsWriting(next)) return;
            setTimeout(maybeExitWriting, 180);
        });
        listen(document, 'click', () => setTimeout(maybeExitWriting, 0), true);
        listen(window, 'resize', () => {
            autosizeAll();
            if (state.writing) layoutWritingCount();
        });
        listen(window, 'scroll', () => {
            if (state.writing) layoutWritingCount();
        }, { passive: true });
        if (window.visualViewport) {
            ['resize', 'scroll'].forEach(type => {
                window.visualViewport.addEventListener(type, () => {
                    NP.publishViewport();
                    NP.layout();
                    if (state.writing) {
                        layoutWritingCount();
                        const field = caretField();
                        if (field) settleField(field);
                    }
                }, { passive: true });
            });
        }

        listen($('blocks'), 'input', onFieldInput);
        listen($('blocks'), 'change', onFieldInput);
        // One delegated click handler for the whole editor: the workspace
        // bar (undo/redo/save/send), the blocks, the menus, the problems
        // line and the dialog rows all carry data-action buttons.
        listen(root, 'click', onClick);
        listen($('blocks'), 'change', event => {
            const target = event.target;
            if (target.dataset && target.dataset.fileInputFor) {
                addFiles(target.dataset.fileInputFor, target.files).then(() => {
                    target.value = '';
                });
            }
        });


        // A trigger either opens its panel or closes it. Switching from one
        // trigger to another is handled inside the panel module, which keeps
        // the single history entry; closing here first would spend that
        // entry and send Back past the page.
        listen($('add-btn'), 'click', event => {
            event.stopPropagation();
            if (panelOpen('add-menu')) { NP.close(); return; }
            openPanel('add-menu', 'add-btn');
        });
        listen($('more-btn'), 'click', event => {
            event.stopPropagation();
            if (panelOpen('more-menu')) { NP.close(); return; }
            openPanel('more-menu', 'more-btn');
        });
        listen($('conflict-btn'), 'click', openConflict);
        listen($('conflict-mine'), 'click', () => resolveConflict('mine'));
        listen($('conflict-theirs'), 'click', () => resolveConflict('theirs'));
        listen($('conflict-cancel'), 'click', () => resolveConflict('later'));
        listen($('restore-btn'), 'click', restorePrevious);
        listen(window, 'online', () => {
            state.net.online = true;
            renderSave();
            toast('Back online · saving again');
        });
        listen(window, 'offline', () => {
            state.net.online = false;
            renderSave();
            toast('Offline · edits keep saving on this device');
        });
        listen($('dev-btn'), 'click', event => {
            event.stopPropagation();
            if (panelOpen('developer-panel')) { NP.close(); return; }
            openPanel('developer-panel', 'dev-btn');
        });

        listen($('preview'), 'click', onPreviewClick);
        listen($('tab-edit'), 'click', () => setTab('edit'));
        listen($('tab-preview'), 'click', () => setTab('preview'));

        listen($('guild-select'), 'change', event => switchGuild(event.target.value));
        listen($('mode-classic'), 'click', () => switchFormat('classic'));
        listen($('mode-v2'), 'click', () => switchFormat('v2'));
        listen($('target-select'), 'change', event => {
            state.doc.target.channelId = event.target.value;
            refreshSend();
            commit();
        });

        // ── menus → dialogs ──────────────────────────────────────
        listen($('templates-btn'), 'click', () => { closeMenus(); openTemplates(); });
        listen($('drafts-btn'), 'click', () => { closeMenus(); openDrafts(); });
        listen($('starters-btn'), 'click', () => { closeMenus(); openStarters(); });
        if ($('starter-list')) {
            listen($('starter-list'), 'click', event => {
                const card = event.target.closest('button.starter');
                if (card) startFromStarter(card.dataset.starter);
            });
        }
        listen($('problems-close'), 'click', () => NP.close());
        listen($('save-name-confirm'), 'click', () => confirmSaveName());
        listen($('save-name-form'), 'submit', event => {
            // Cancel is a submit button in a method="dialog" form: let the
            // browser close the dialog. Preventing that submit (which this
            // handler does for Enter) turned Cancel into "try to save with an
            // empty name", so the only way out was Escape.
            if (event.submitter && event.submitter.value === 'cancel') return;
            // Enter in the field must save, not just close the dialog.
            event.preventDefault();
            confirmSaveName();
        });
        listen($('new-draft-btn'), 'click', () => createDraftFromDialog());
        listen($('drafts-dialog'), 'submit', event => {
            if (event.submitter && event.submitter.value === 'close') return;
            event.preventDefault();
            createDraftFromDialog();
        });
        listen($('json-btn'), 'click', () => { closeMenus(); openJson(); });
        listen($('payload-btn'), 'click', () => { closeMenus(); openDeveloper(); });
        listen($('reset-draft'), 'click', () => { closeMenus(); resetDraft(); });
        listen($('copy-v2'), 'click', () => { closeMenus(); openLossDialog(); });
        listen($('actionsets-btn'), 'click', () => { closeMenus(); openActionSets(); });
        listen($('as-add-action'), 'click', addActionDraft);
        listen($('as-import'), 'click', importDraftActionSets);
        listen($('portable-import'), 'click', importDraftActionSets);
        listen($('classic-draft-btn'), 'click', importClassicDraft);
        readClassicDraft().then(draft => { $('classic-draft-btn').hidden = !draft; });
        listen($('as-save'), 'click', saveActionSet);
        listen($('as-new'), 'click', () => { editActionSet(null); $('as-status').textContent = 'New Action Set'; $('as-name').focus(); });

        // ── templates ────────────────────────────────────────────
        listen($('template-save'), 'click', saveTemplate);
        listen($('template-load'), 'click', loadTemplate);
        listen($('template-delete'), 'click', deleteTemplate);
        listen($('template-select'), 'change', event => {
            $('template-name').value = event.target.value || '';
            $('template-delete').dataset.armed = '';
            const saveButton = $('template-save');
            if (saveButton) saveButton.dataset.armed = '';
            refreshTemplateBackup(event.target.value);
        });
        listen($('template-restore'), 'click', () => restoreTemplateRow());

        // ── JSON ─────────────────────────────────────────────────
        ['import', 'studio', 'discord'].forEach(tab => {
            listen($('json-tab-' + tab), 'click', () => setJsonTab(tab));
        });
        listen($('json-import-btn'), 'click', () => importJsonText($('json-input').value));
        listen($('json-format-btn'), 'click', formatJsonBox);
        listen($('json-input'), 'input', checkJsonInput);
        listen($('json-upload'), 'click', () => $('json-file').click());
        listen($('json-file'), 'change', event => {
            if (event.target.files && event.target.files[0]) jsonUploadFile(event.target.files[0]);
            event.target.value = '';
        });
        listen($('json-studio-copy'), 'click', () => copyText($('json-studio-box').value));
        listen($('json-discord-copy'), 'click', () => copyText($('json-discord-box').value));
        listen($('json-studio-download'), 'click', () => downloadJson('nero-studio.json', $('json-studio-box').value));
        listen($('json-discord-download'), 'click', () => downloadJson('discord-payload.json', $('json-discord-box').value));

        // ── developer ────────────────────────────────────────────
        listen($('payload-copy'), 'click', () => copyText($('payload-json').textContent));
        listen($('payload-download'), 'click', () => downloadJson('payload.json', $('payload-json').textContent));

        // ── formatting / mentions / emoji ────────────────────────
        if ($('send-btn')) listen($('send-btn'), 'click', sendMessage);
        listen($('format-bar'), 'click', event => {
            const button = event.target.closest('[data-format]');
            if (button) applyFormat(button.dataset.format);
        });
        listen($('mention-close'), 'click', () => { NP.close(); maybeExitWriting(); });
        listen($('emoji-close'), 'click', () => { NP.close(); maybeExitWriting(); });
        listen($('insert-mention'), 'click', openMention);
        listen($('insert-emoji'), 'click', openEmoji);
        listen($('mention-channel-insert'), 'click', () => mentionInsert('channel'));
        listen($('mention-role-insert'), 'click', () => mentionInsert('role'));
        listen($('mention-user-insert'), 'click', () => mentionInsert('user'));
        listen($('mention-everyone'), 'click', () => mentionInsert('everyone'));
        listen($('mention-here'), 'click', () => mentionInsert('here'));
        listen($('emoji-search'), 'input', event => renderEmojiGrid(event.target.value));
        listen($('emoji-grid'), 'click', event => {
            const button = event.target.closest('[data-emoji]');
            if (button && insertSnippet(button.dataset.emoji)) bumpEmoji(button);
        });
        listen($('emoji-raw-import'), 'click', importEmoji);
        listen($('emoji-grid'), 'mouseover', event => {
            const button = event.target.closest('[data-emoji]');
            if (button) showEmojiHover(button);
        });
        listen($('emoji-grid'), 'mouseleave', () => showEmojiHover(null));
        listen($('emoji-external'), 'click', showExternalEmoji);
        listen($('emoji-raw-insert'), 'click', () => {
            const value = ($('emoji-raw').value || '').trim();
            if (!value) {
                $('emoji-status').textContent = 'Paste an emoji ID or <:name:id> first.';
                return;
            }
            insertSnippet(value);
        });

        listen($('retry-save'), 'click', saveNow);
        listen($('copy-payload'), 'click', async () => {
            closeMenus();
            const text = JSON.stringify(D.toPayload(state.doc), null, 2);
            await copyText(text);
        });

        // Outside click / Escape close menus (dialogs close natively).
        listen(document, 'click', event => {
            const path = event.composedPath ? event.composedPath() : [];
            if (path.indexOf(host) === -1) closeMenus();
        });
        listen(root, 'keydown', event => {
            if (event.key === 'Escape') closeMenus();
        });
        listen(window, 'keydown', event => {
            const target = event.target;
            const typing = target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA');
            const mod = event.ctrlKey || event.metaKey;
            if (mod && (event.key === 's' || event.key === 'S')) {
                event.preventDefault();
                saveFromBar();
                return;
            }
            if (typing) return;
            if (!mod) return;
            if (event.key === 'z' && !event.shiftKey) {
                event.preventDefault();
                undo();
            } else if ((event.key === 'z' && event.shiftKey) || event.key === 'y') {
                event.preventDefault();
                redo();
            }
        });

        listen($('loss-dialog'), 'close', () => {
            if ($('loss-dialog').returnValue === 'confirm') confirmConversion();
        });

        listen(document, 'visibilitychange', () => {
            if (document.visibilityState === 'hidden') flushSave();
        });
        listen(window, 'pagehide', () => flushSave());
        listen(window, 'beforeunload', event => {
            if (state.save.status === 'dirty' || state.save.status === 'error') {
                event.preventDefault();
                event.returnValue = '';
            }
        });
        listen(window, 'scroll', () => {
            state.scroll[state.mobileTab] = window.scrollY;
        }, { passive: true });
        listen(window, 'resize', measureTopbar);
    }

    // ── toast ────────────────────────────────────────────────────
    // ── sending (Classic only): the same route and request shape as the old page ──
    let pendingSend = null;
    let sending = false;

    function sendBlocker() {
        if (!state.doc || state.doc.format !== 'classic') return 'Sending Components V2 is not built yet.';
        if (!(state.doc.target && state.doc.target.channelId)) return 'Pick a channel first.';
        const errors = D.validate(state.doc).filter(i => i.severity === 'error');
        if (errors.length) return 'Fix the problems first: ' + errors[0].message;
        const legacy = L.toSendPayload(state.doc);
        if ((legacy.buttons || []).some(b => !b.role_id)) {
            return 'Only role buttons can be sent for now (no link or action buttons).';
        }
        // The send route requires these even when the message has buttons or menus.
        if (!legacy.content && !(legacy.embeds || []).length && !sendFiles().length) {
            return 'Add text, an embed or a file. Buttons and menus cannot be sent alone.';
        }
        return '';
    }

    function sendFiles() {
        const files = [];
        (state.doc.blocks || []).forEach(block => {
            if (block.type === 'attachments') files.push.apply(files, block.files || []);
        });
        return files;
    }

    function refreshSend() {
        const button = $('send-btn');
        if (!button || !state.doc) return;
        const reason = sending ? 'Sending…' : sendBlocker();
        // Stays clickable so a phone user can read why: a disabled button has no tooltip there.
        button.disabled = sending;
        button.setAttribute('aria-disabled', reason ? 'true' : 'false');
        button.style.opacity = reason ? '0.5' : '';
        button.title = reason || 'Send to the selected channel';
    }

    async function sendMessage() {
        if (sending) return;
        const reason = sendBlocker();
        if (reason) { toast(reason); return; }
        const channelId = state.doc.target.channelId;
        const select = $('target-select');
        const label = select && select.selectedOptions && select.selectedOptions[0]
            ? select.selectedOptions[0].textContent.trim() : 'the selected channel';
        const payload = L.toSendPayload(state.doc);
        const files = sendFiles();
        const missing = files.filter(f => !state.assets.get(f.assetId));
        if (missing.length) { toast('Attach "' + missing[0].name + '" again: its file is gone.'); return; }
        if (!window.confirm('Send this message to ' + label + ' now? This cannot be undone.')) return;

        // Same content retried after a failure keeps its nonce, so Discord can drop a duplicate.
        const fingerprint = JSON.stringify([channelId, payload, files.map(f => [f.assetId, f.name, f.size])]);
        if (!pendingSend || pendingSend.fingerprint !== fingerprint) {
            pendingSend = { fingerprint: fingerprint,
                nonce: 'n' + Date.now().toString(36) + Math.random().toString(36).substring(2, 8) };
        }
        const form = new FormData();
        form.append('channel_id', channelId);
        form.append('payload_json', JSON.stringify(Object.assign({}, payload, { nonce: pendingSend.nonce })));
        files.forEach(f => form.append('files', state.assets.get(f.assetId), f.name));

        sending = true;
        refreshSend();
        try {
            if (navigator.onLine === false) throw new Error('You are offline.');
            const response = await fetch('/api/embedbuilder/send', {
                method: 'POST', credentials: 'same-origin',
                headers: { 'X-CSRF-Token': window.__CSRF_TOKEN__ || '' }, body: form,
            });
            const data = await response.json().catch(() => null);
            if (!data || !data.success) {
                throw new Error((data && (data.error || data.message)) || ('HTTP ' + response.status));
            }
            pendingSend = null;
            toast('Message sent to Discord.');
        } catch (error) {
            window.alert('Not sent, or not confirmed: ' + error.message
                + '\n\nCheck the channel before sending again.');
        } finally {
            sending = false;
            refreshSend();
        }
    }

    function toast(message) {
        const node = $('toast');
        if (!node) return;
        node.textContent = message;
        node.hidden = false;
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => { node.hidden = true; }, 2600);
    }

    // ── dashboard shell integration ──────────────────────────────
    // The dashboard topbar is sticky and belongs to the shell, not to this
    // page. Its measured height is published as a custom property so the
    // editor's sticky header, phone tabs and sticky preview stop just below
    // it instead of sliding underneath.
    function measureTopbar() {
        if (!host) return;
        const topbar = document.querySelector('.topbar');
        const height = topbar ? Math.round(topbar.getBoundingClientRect().height) : 0;
        host.style.setProperty('--ne-topbar-h', (height || 66) + 'px');
        // Everything sticky at the top of the editor — its own header and the
        // workspace bar — shares one line under the shell topbar, so the
        // tallest of them is the line a pinned block header must clear. They
        // sit side by side, not stacked: adding their heights would leave a
        // dead band between the chrome and the pinned header.
        const stickyHeight = selector => {
            const node = root.querySelector(selector);
            if (!node) return 0;
            const style = getComputedStyle(node);
            if (style.display === 'none' || style.visibility === 'hidden') return 0;
            if (style.position !== 'sticky' && style.position !== 'fixed') return 0;
            return Math.round(node.getBoundingClientRect().height || parseFloat(style.height) || 0);
        };
        const headerHeight = stickyHeight('.app-header');
        const barHeight = stickyHeight('.workspace-bar');
        // One pane at a time is a phone layout: the Edit/Preview tabs pin
        // first, then the workspace bar under them, then the block headers.
        // On a wide screen the bar shares a line with the header instead, so
        // the taller of the two wins.
        const phone = window.matchMedia('(max-width: 980px)').matches;
        const tabsHeight = phone ? stickyHeight('.mobile-tabs') : 0;
        host.style.setProperty('--ne-header-h', (phone ? tabsHeight : 0) + 'px');
        host.style.setProperty('--ne-sticky-top',
            Math.round((height || 66) + (phone
                ? tabsHeight + barHeight
                : Math.max(headerHeight, barHeight))) + 'px');
    }

    function init(hostEl, ctx) {
        if (host) destroy();
        host = hostEl;
        root = host.attachShadow({ mode: 'open' });
        const template = host.querySelector('template');
        if (!template) throw new Error('nero editor: <template id="nero-editor-shell"> is missing');
        root.appendChild(template.content.cloneNode(true));

        resetState();
        state.lockedGuild = Boolean(host.dataset.guildId);
        if (state.lockedGuild) {
            D.setContext([{
                id: String(host.dataset.guildId),
                name: host.dataset.guildName || '',
                roles: [],
                channels: [],
            }]);
        }
        host.dataset.embedded = '1';
        delete host.dataset.pane;
        measureTopbar();

        if (NP) NP.mount(root, host);
        window.NeroProto = debugSurface();
        boot();
        refreshUploadLimits();
        return ctx;
    }

    function destroy() {
        bound.slice().forEach(entry => {
            try { entry[0].removeEventListener(entry[1], entry[2], entry[3]); } catch (error) { /* detached */ }
        });
        bound = [];
        if (NP) NP.close({ history: false });
        try { document.documentElement.style.removeProperty('overflow-anchor'); } catch (error) { /* older engine */ }
        if (host) {
            delete host.dataset.writing;
            host.style.removeProperty('--ne-sheet-h');
            host.style.removeProperty('--ne-panel-h');
        }
        clearTimeout(state.saveTimer);
        clearTimeout(toastTimer);
        state.urls.forEach(url => {
            try { URL.revokeObjectURL(url); } catch (error) { /* already gone */ }
        });
        state.urls.clear();
        if (root) root.innerHTML = '';
        root = null;
        if (host) {
            delete host.dataset.embedded;
            delete host.dataset.pane;
            host.style.removeProperty('--ne-topbar-h');
        }
        host = null;
        if (window.NeroProto && window.NeroProto.__neroPreview) delete window.NeroProto;
        resetState();
    }

    // ── test/debug surface (read-only) ───────────────────────────
    function debugSurface() {
        return {
            __neroPreview: true,
            payload: () => D.toPayload(state.doc),
            doc: () => state.doc,
            issues: () => state.issues.slice(),
            save: () => Object.assign({}, state.save),
            tab: () => state.mobileTab,
            openBlocks: () => Array.from(state.open),
            attachmentNames: () => D.attachmentsOf(state.doc).map(f => f.name),
            attachmentBytes: () => state.assets.size,
            componentCount: () => D.v2Budget(D.toPayload(state.doc)).components,
            textChars: () => D.v2Budget(D.toPayload(state.doc)).textChars,
            flush: () => flushSave(),
            legacy: () => L.toLegacy(state.doc),
            report: (text) => {
                const parsed = L.parse(text || JSON.stringify(L.toLegacy(state.doc)));
                return parsed.ok ? L.fromLegacy(parsed.value, { guildId: state.guildId }).report : parsed;
            },
            limits: () => Object.assign({}, state.limits),
            starters: () => (window.NeroStarters ? window.NeroStarters.list(state.format).map(e => e.id) : []),
            startStarter: (id) => startFromStarter(id),
            history: () => ({ past: state.history.past.length, future: state.history.future.length }),
            undo: () => undo(),
            redo: () => redo(),
            duplicateBlock: (id) => duplicateBlock(id),
            duplicateItem: (id, arr, index) => duplicateItem(id, arr, index),
            attached: () => D.attachmentsOf(state.doc).map(f => ({ name: f.name, size: f.size })),
            templates: () => state.templates.slice(),
            // round 5: the named template this message is saved as
            template: () => ({
                name: state.template.name,
                dirty: state.template.name ? templateDirty() : null,
                text: $('template-state') ? $('template-state').textContent : '',
                hidden: $('template-state') ? $('template-state').hidden : null,
                button: $('save-btn')
                    ? { state: $('save-btn').dataset.state || '', disabled: $('save-btn').disabled }
                    : null,
                shape: state.template.shape || 'wrapped',
                blocked: !!state.template.blocked,
                kept: state.template.kept || 0,
                snapshot: state.template.snapshot || '',
            }),
            templateRow: (name) => state.template.name === name
                ? L.toLegacy(state.doc) : null,
            backup: () => state.templateBackup || null,
            // The copy kept before an overwrite, as the device holds it.
            backupRow: (name) => window.NeroDraft.loadRowBackup(
                state.guildId, state.format, String(name || state.template.name || '').toLowerCase()),
            snapshotNow: () => templateSnapshot(),
            saveNow: () => saveFromBar(),
            draft: () => ({
                id: window.NeroDraft.activeId(state.guildId, state.format),
                name: state.draftName,
            }),
            drafts: () => window.NeroDraft.listDrafts(state.guildId, state.format),
            refreshTemplates: () => refreshTemplates(),
            loadTemplate: (name) => {
                const select = $('template-select');
                select.value = name;
                return loadTemplate();
            },
            saveTemplate: (name) => {
                $('template-name').value = name;
                return saveTemplate();
            },
            openTemplateDialog: () => openTemplates(),
            openJson: () => openJson(),
            importJson: (text) => importJsonText(text),
            studioJson: () => studioJson(),
            discordJson: () => discordJson(),
            downloads: () => (state.downloads || []).slice(),
            insert: (text) => insertSnippet(text),
            focusField: (selector) => {
                const el = root.querySelector(selector);
                if (el) {
                    el.focus();
                    state.focused = el;
                }
                return !!el;
            },
            menus: () => Object.keys(MENUS).filter(id => panelOpen(id)),
            status: () => ({ status: state.save.status, error: state.save.error,
                dot: $('save-dot') ? $('save-dot').className : '',
                text: $('save-status') ? $('save-status').textContent : '' }),
            net: () => ({ online: state.net.online }),
            setOnline: (value) => {
                state.net.online = !!value;
                renderSave();
            },
            conflict: () => state.conflict,
            resolveConflict: (choice) => resolveConflict(choice),
            restorable: () => state.restorable,
            keepRestorable: (label) => keepRestorable(label),
            restore: () => restorePrevious(),
            restoreExists: () => window.NeroDraft.loadRestore(state.guildId, state.format)
                .then(v => !!v).catch(() => false),
            sim: () => {
                const box = $('preview-sim');
                return box && !box.hidden ? box.textContent : '';
            },
            simEdit: () => (root.querySelector('[data-sim-edit]') || {}).dataset
                ? root.querySelector('[data-sim-edit]').dataset.simEdit : null,
            closeSim: () => hideSimCard(),
            editBlockFromPreview: (id) => editBlockFromPreview(id),
            previewItems: () => previewNodes().map(n => n.dataset.neItem + ':' + (n.dataset.customId || '')),
            workspace: () => {
                const bar = $('workspace-bar');
                if (!bar) return null;
                const guild = $('guild-select');
                return {
                    visible: !bar.hidden,
                    server: guild ? guild.options[guild.selectedIndex] && guild.options[guild.selectedIndex].text : '',
                    target: ($('target-select') || {}).value || '',
                    undoDisabled: $('undo-btn').disabled,
                    redoDisabled: $('redo-btn').disabled,
                };
            },
            actionSetRows: () => state.actionSets.length,
            menusOpen: () => (NP ? NP.current() : null),
            panel: () => (NP ? NP.current() : null),
            panelRect: () => {
                const id = NP ? NP.current() : null;
                const node = id ? $('' + id) : null;
                if (!node) return null;
                const rect = node.getBoundingClientRect();
                return { id: id, top: rect.top, bottom: rect.bottom, left: rect.left, right: rect.right, height: rect.height };
            },
            caret: () => (state.caret && state.caret.el ? {
                path: state.caret.el.dataset ? state.caret.el.dataset.path : null,
                start: state.caret.start,
                end: state.caret.end,
            } : null),
            writing: () => ({ on: state.writing, attr: host ? host.dataset.writing === '1' : false }),
            fieldRect: (selector) => {
                const el = root.querySelector(selector);
                if (!el) return null;
                const rect = el.getBoundingClientRect();
                return { top: rect.top, bottom: rect.bottom, left: rect.left, right: rect.right, height: rect.height };
            },
            caretLine: (selector) => {
                const el = root.querySelector(selector);
                if (!el) return null;
                try { return fieldCaretRect(el, el.value.length); } catch (error) { return null; }
            },
            actionSets: () => state.actionSets.map(set => ({
                id: set.id, name: set.name, actions: (set.actions || []).length,
                inUse: Number(set.in_use_count) || 0,
            })),
            openActionSets: () => openActionSets(),
            dialogOpen: () => Array.from(root.querySelectorAll('dialog')).filter(d => d.open).map(d => d.id),
            previewSourceHash: () => $('preview').dataset.payloadHash,
            payloadHash: () => P.hash(JSON.stringify(D.toPayload(state.doc))),
            previewComponentCount: () => Number($('preview').dataset.componentCount),
            scrolls: () => Object.assign({}, state.scroll),
            guildId: () => state.guildId,
        };
    }

    window.NERO = window.NERO || {};
    window.NERO.pages = window.NERO.pages || {};
    window.NERO.pages['nero-editor-preview'] = { init: init, destroy: destroy };
    // Kept for the preview's own tests and for calling init() directly.
    window.NeroEditorApp = { init: init, destroy: destroy };
})();
