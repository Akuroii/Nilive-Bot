/* ═══════════════════════════════════════════════════════════════
   Nero message editor — preview-build behaviour (local, mock data).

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

   Nothing here sends, fetches or touches the database. Drafts live in
   IndexedDB per (guild, format) through editor-draft.js.
   ═══════════════════════════════════════════════════════════════ */
(function () {
    'use strict';

    const D = window.NeroDoc;
    const F = window.NeroFixtures;
    const P = window.NeroPreview;

    const SAVE_DELAY = 700;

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
        button.appendChild(h('span', 'item-title-text', label));
        return button;
    }

    function itemTools(block, path, index) {
        const wrap = h('div', 'item-tools');
        wrap.appendChild(actionButton('Move up', { action: 'move-item', id: block.id, arr: JSON.stringify(path), index: index, dir: '-1', icon: 'up' }));
        wrap.appendChild(actionButton('Move down', { action: 'move-item', id: block.id, arr: JSON.stringify(path), index: index, dir: '1', icon: 'down' }));
        wrap.appendChild(actionButton('Remove', { action: 'remove-item', id: block.id, arr: JSON.stringify(path), index: index, icon: 'trash' }, 'danger'));
        return wrap;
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
        const colorRow = h('div', 'inline-row');
        colorRow.appendChild(textInput(block, ['color'], { type: 'color' }));
        colorRow.appendChild(textInput(block, ['color'], { placeholder: '#7c5cbf' }));
        grid.appendChild(field('Colour', colorRow));
        grid.appendChild(field('Author', textInput(block, ['author'], { placeholder: 'Who wrote it' })));
        grid.appendChild(field('Author icon URL', textInput(block, ['authorIcon'], { placeholder: 'https://…' })));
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
        if (!block.files.length) list.appendChild(h('p', 'hint', 'No files yet. Attachments are part of the message and are saved in the draft.'));
        wrap.appendChild(list);
        return wrap;
    }

    function bodyRoleButtons(block) {
        const wrap = h('div', 'stack');
        const panel = h('div', 'grid three panel-grid');
        panel.appendChild(field('Panel mode', selectInput(block, ['panel', 'exclusive'], [
            { value: 0, label: 'Normal' },
            { value: 1, label: 'Exclusive' },
        ])));
        panel.appendChild(field('Max roles', textInput(block, ['panel', 'maxRoles'], { type: 'number', min: 0, max: 25 })));
        panel.appendChild(field('Confirmation', checkInput(block, ['panel', 'requireConfirmation'], 'Ask before granting')));
        wrap.appendChild(panel);

        const items = h('div', 'items');
        items.appendChild(h('h4', 'items-title', 'Buttons'));
        (block.buttons || []).forEach((button, index) => {
            const item = h('div', 'item');
            item.appendChild(itemToggle('Button ' + (index + 1) + (button.label ? ' · ' + button.label : ''), block, ['buttons'], index));
            const body = h('div', 'item-body');
            const grid = h('div', 'grid two');
            grid.appendChild(field('Label', textInput(block, ['buttons', index, 'label'], { maxlength: 80 })));
            grid.appendChild(field('Role', selectInput(block, ['buttons', index, 'roleId'], roleOptions(state.guildId, false))));
            grid.appendChild(field('Style', selectInput(block, ['buttons', index, 'style'], [
                { value: 'primary', label: 'Blurple' },
                { value: 'secondary', label: 'Grey' },
                { value: 'success', label: 'Green' },
                { value: 'danger', label: 'Red' },
            ])));
            grid.appendChild(field('Emoji', textInput(block, ['buttons', index, 'emoji'], { placeholder: '🎮 or <:name:id>' })));
            grid.appendChild(field('Required role', selectInput(block, ['buttons', index, 'requiredRoleId'], roleOptions(state.guildId, true))));
            grid.appendChild(field('Expiry (days)', textInput(block, ['buttons', index, 'expiryDays'], { type: 'number', min: 0, max: 365 })));
            body.appendChild(grid);
            body.appendChild(checkInput(block, ['buttons', index, 'boosterOnly'], 'Boosters only'));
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
        wrap.appendChild(field('Placeholder', textInput(block, ['placeholder'], { maxlength: 150 })));
        const items = h('div', 'items');
        items.appendChild(h('h4', 'items-title', 'Options'));
        (block.options || []).forEach((option, index) => {
            const item = h('div', 'item');
            const grid = h('div', 'grid two');
            grid.appendChild(field('Label', textInput(block, ['options', index, 'label'], { maxlength: 100 })));
            grid.appendChild(field('Role', selectInput(block, ['options', index, 'roleId'], roleOptions(state.guildId, false))));
            grid.appendChild(field('Description', textInput(block, ['options', index, 'description'], { maxlength: 100 })));
            grid.appendChild(field('Emoji', textInput(block, ['options', index, 'emoji'])));
            grid.appendChild(field('Required role', selectInput(block, ['options', index, 'requiredRoleId'], roleOptions(state.guildId, true))));
            grid.appendChild(field('Expiry (days)', textInput(block, ['options', index, 'expiryDays'], { type: 'number', min: 0, max: 365 })));
            item.appendChild(grid);
            const foot = h('div', 'item-foot');
            foot.appendChild(checkInput(block, ['options', index, 'boosterOnly'], 'Boosters only'));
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
        wrap.appendChild(field('Placeholder', textInput(block, ['placeholder'], { maxlength: 150 })));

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
        colorRow.appendChild(textInput(block, ['accentColor'], { type: 'color' }));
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
        article.dataset.blockId = block.id;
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
        const summary = h('span', 'block-summary', D.describe(block, state.doc));
        summary.dataset.summaryFor = block.id;
        toggle.appendChild(summary);
        head.appendChild(toggle);

        const actions = h('div', 'block-actions');
        actions.appendChild(actionButton('Move up', { action: 'move-up', id: block.id, icon: 'up' }));
        actions.appendChild(actionButton('Move down', { action: 'move-down', id: block.id, icon: 'down' }));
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
            empty.appendChild(h('p', null, 'Add a block below, or load a fixture from the toolbar to see a realistic message.'));
            container.appendChild(empty);
            return;
        }
        state.doc.blocks.forEach(block => container.appendChild(renderBlock(block, 0)));
    }

    function updateSummaries() {
        root.querySelectorAll('[data-summary-for]').forEach(node => {
            const found = findBlock(node.dataset.summaryFor);
            if (found) node.textContent = D.describe(found.block, state.doc);
        });
        root.querySelectorAll('[data-counter-for]').forEach(node => {
            if (typeof node.updateCount === 'function') node.updateCount();
        });
    }

    // ── palette ──────────────────────────────────────────────────
    function renderPalette() {
        const palette = $('palette');
        palette.textContent = '';
        palette.appendChild(h('h4', 'items-title', 'Add a block'));
        const list = h('div', 'palette-list');
        const types = state.format === 'v2'
            ? ['text', 'container', 'section', 'media', 'separator', 'collapsible', 'role_buttons', 'role_select', 'action_menu', 'attachments']
            : ['text', 'embed', 'attachments', 'role_buttons', 'role_select', 'action_menu'];
        types.forEach(type => {
            const button = h('button', 'palette-btn');
            button.type = 'button';
            button.dataset.action = 'add-block';
            button.dataset.type = type;
            button.appendChild(icon('add'));
            button.appendChild(h('span', null, (D.BLOCK_TYPES[type] || {}).label || type));
            list.appendChild(button);
        });
        palette.appendChild(list);
    }

    // ── preview / payload / issues ───────────────────────────────
    function attachmentUrlMap() {
        const map = {};
        D.attachmentsOf(state.doc).forEach(file => {
            const url = state.urls.get(file.assetId);
            if (url) map[file.name] = url;
        });
        return map;
    }

    function renderPreview() {
        const payload = D.toPayload(state.doc);
        state.payload = payload;
        P.render($('preview'), payload, { attachmentUrls: attachmentUrlMap() });
        $('payload-json').textContent = JSON.stringify(payload, null, 2);
        $('payload-meta').textContent = payload.components
            ? D.v2Budget(payload).components + ' components · ' + D.v2Budget(payload).textChars + ' text characters'
            : (payload.embeds || []).length + ' embeds · ' + (payload.components || []).length + ' action rows';
    }

    function renderBudget() {
        const budget = $('budget');
        if (!state.doc) return;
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
        box.textContent = '';
        const errors = state.issues.filter(i => i.severity === 'error');
        const warnings = state.issues.filter(i => i.severity === 'warn');
        if (!errors.length && !warnings.length) {
            box.appendChild(h('p', 'issue ok', '✓ No blocking issues.'));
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
        dot.className = 'dot ' + status.status;
        const retry = $('retry-save');
        retry.hidden = status.status !== 'error';
        if (status.status === 'error') {
            text.textContent = 'Draft not saved — ' + status.error;
        } else if (status.status === 'saving') {
            text.textContent = 'Saving draft…';
        } else if (status.status === 'dirty') {
            text.textContent = 'Unsaved changes…';
        } else if (status.status === 'saved') {
            const time = status.at ? new Date(status.at) : new Date();
            text.textContent = 'Draft saved · ' + time.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        } else if (status.status === 'loading') {
            text.textContent = 'Loading draft…';
        } else {
            text.textContent = 'New draft';
        }
        renderDraftMeta();
    }

    function renderDraftMeta() {
        if (!state.doc) return;
        const guild = D.guildById(state.guildId);
        const files = D.attachmentsOf(state.doc).length;
        $('draft-meta').textContent = guild.name + ' · ' +
            (state.format === 'v2' ? 'Components V2' : 'Classic') + ' · ' +
            (files ? files + ' attachment' + (files === 1 ? '' : 's') : 'no attachments') +
            ' · preview build';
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
        const seq = ++state.saveSeq;
        const guild = state.guildId;
        const format = state.format;
        const snapshot = D.cloneDoc(state.doc);
        const assets = new Map(state.assets);
        state.save = { status: 'saving', error: null, at: state.save.at };
        renderSave();
        try {
            const result = await window.NeroDraft.saveDraft(guild, format, snapshot, assets);
            if (seq !== state.saveSeq) return;
            state.save = { status: 'saved', error: null, at: result.updatedAt };
        } catch (error) {
            if (seq !== state.saveSeq) return;
            state.save = { status: 'error', error: error.message || String(error), at: null };
        }
        renderSave();
    }

    async function flushSave() {
        if (state.save.status === 'dirty' || state.save.status === 'saving') await saveNow();
    }

    // ── operations ───────────────────────────────────────────────
    function commit(options) {
        options = options || {};
        state.issues = D.validate(state.doc);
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
        const removed = found.list.splice(found.index, 1)[0];
        found.list.splice(target, 0, removed);
        renderBlocks();
        commit();
    }

    function removeBlock(id) {
        const found = findBlock(id);
        if (!found) return;
        found.list.splice(found.index, 1);
        state.open.delete(id);
        renderBlocks();
        commit();
        toast('Block removed');
    }

    function addBlock(type, parentId) {
        const block = D.makeBlock(type);
        if (type === 'text') block.text = '';
        if (type === 'role_buttons') block.buttons = [];
        if (parentId) {
            const found = findBlock(parentId);
            if (!found) return;
            found.block.children = found.block.children || [];
            found.block.children.push(block);
            state.open.add(parentId);
        } else {
            state.doc.blocks.push(block);
        }
        state.open.add(block.id);
        renderBlocks();
        commit();
        const node = root.querySelector('[data-block-id="' + block.id + '"]');
        if (node) node.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }

    function addItem(blockId, arrPath, factoryName) {
        const found = findBlock(blockId);
        if (!found) return;
        const factory = FACTORIES[factoryName];
        if (!factory) return;
        const list = getPath(found.block, arrPath);
        if (!Array.isArray(list)) return;
        list.push(factory());
        rerenderBlock(blockId);
        commit();
    }

    function removeItem(blockId, arrPath, index) {
        const found = findBlock(blockId);
        if (!found) return;
        const list = getPath(found.block, arrPath);
        if (!Array.isArray(list)) return;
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
        const removed = list.splice(index, 1)[0];
        list.splice(target, 0, removed);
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
        list.push(factory());
        rerenderBlock(blockId);
        commit();
    }

    function removeDocItem(blockId, arrPath, index) {
        const list = getPath(state.doc, arrPath);
        if (!Array.isArray(list)) return;
        list.splice(index, 1);
        rerenderBlock(blockId);
        commit();
    }

    // ── attachments ──────────────────────────────────────────────
    async function addFiles(blockId, fileList) {
        const found = findBlock(blockId);
        if (!found) return;
        const files = Array.prototype.slice.call(fileList);
        for (const file of files) {
            const id = D.uid('asset');
            state.assets.set(id, file);
            found.block.files.push({
                assetId: id,
                name: file.name,
                mime: file.type || 'application/octet-stream',
                size: file.size,
            });
        }
        rebuildUrls();
        rerenderBlock(blockId);
        commit();
        await saveNow();
        toast(files.length + ' file' + (files.length === 1 ? '' : 's') + ' attached and saved');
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

    // ── mode / guild / fixtures / conversion ─────────────────────
    async function boot() {
        fillGuilds();
        fillTargets();
        bindEvents();
        if (state.lockedGuild) {
            // The page is rendered for ONE real guild (server-side, from the
            // session). The fake second server from the prototype is not
            // offered, and the picker is hidden rather than faked.
            state.guildId = String(host.dataset.guildId);
            const control = $('guild-select').closest('.control');
            if (control) control.hidden = true;
        } else {
            state.guildId = readPref('guild') || D.GUILDS[0].id;
        }
        state.format = readPref('format') === 'v2' ? 'v2' : 'classic';
        $('guild-select').value = state.guildId;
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
        state.save = { status: 'loading', error: null, at: null };
        renderSave();
        let loaded = { doc: null, assets: new Map() };
        try {
            loaded = await window.NeroDraft.loadDraft(state.guildId, state.format);
        } catch (error) {
            state.save = { status: 'error', error: 'Draft storage is unavailable (' + (error.message || error) + ').', at: null };
        }
        state.doc = normalizeDoc(loaded.doc) || D.newDocument(state.guildId, state.format);
        state.assets = loaded.assets || new Map();
        state.open = new Set();
        rebuildUrls();
        renderPalette();
        renderBlocks();
        commit({ save: false });
        if (state.save.status !== 'error') {
            state.save = loaded.doc
                ? { status: 'saved', error: null, at: loaded.updatedAt || new Date().toISOString() }
                : { status: 'new', error: null, at: null };
        }
        renderSave();
        renderTargets();
    }

    function normalizeDoc(doc) {
        if (!doc || typeof doc !== 'object') return null;
        if (!Array.isArray(doc.blocks)) return null;
        if (!Array.isArray(doc.actionSets)) doc.actionSets = [];
        if (!doc.target) doc.target = { channelId: '' };
        doc.format = doc.format === 'v2' ? 'v2' : 'classic';
        return doc;
    }

    function fillGuilds() {
        const select = $('guild-select');
        D.GUILDS.forEach(guild => {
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
        const none = h('option', null, 'Pick a channel or thread (mock)');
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
        $('copy-v2').disabled = state.format !== 'classic';
        $('scope-hint').textContent = state.format === 'v2'
            ? 'Components V2: no content field, no embeds. 40 components and 4000 text characters.'
            : 'Classic: content, embeds and action rows. Blocks edit in place, top to bottom.';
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

    async function loadFixture(id) {
        const doc = F.load(id, state.guildId, state.format);
        if (!doc) return;
        state.doc = normalizeDoc(doc);
        state.assets = new Map();
        state.open = new Set();
        rebuildUrls();
        renderPalette();
        renderBlocks();
        commit({ save: false });
        await saveNow();
        toast('Fixture loaded: ' + (F.CATALOG.find(f => f.id === id) || {}).label);
        closeFixtures();
    }

    function openFixtures() {
        const menu = $('fixtures-menu');
        menu.textContent = '';
        F.CATALOG.filter(entry => entry.formats.indexOf(state.format) !== -1).forEach(entry => {
            const button = h('button', 'menu-item', entry.label);
            button.type = 'button';
            button.dataset.fixture = entry.id;
            menu.appendChild(button);
        });
        const note = h('p', 'hint', 'Fixtures replace this draft with mock content. Nothing is sent.');
        menu.appendChild(note);
        menu.hidden = false;
        $('fixtures-btn').setAttribute('aria-expanded', 'true');
    }

    function closeFixtures() {
        $('fixtures-menu').hidden = true;
        $('fixtures-btn').setAttribute('aria-expanded', 'false');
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

    // ── events ───────────────────────────────────────────────────
    function onFieldInput(event) {
        const target = event.target;
        if (!target.dataset || !target.dataset.path) return;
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
        commit();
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
            case 'add-block':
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
            case 'goto-block': {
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
        listen($('blocks'), 'input', onFieldInput);
        listen($('blocks'), 'change', onFieldInput);
        listen($('blocks'), 'click', onClick);
        listen($('blocks'), 'change', event => {
            const target = event.target;
            if (target.dataset && target.dataset.fileInputFor) {
                addFiles(target.dataset.fileInputFor, target.files).then(() => {
                    target.value = '';
                });
            }
        });

        listen($('palette'), 'click', onClick);

        listen($('tab-edit'), 'click', () => setTab('edit'));
        listen($('tab-preview'), 'click', () => setTab('preview'));

        listen($('guild-select'), 'change', event => switchGuild(event.target.value));
        listen($('mode-classic'), 'click', () => switchFormat('classic'));
        listen($('mode-v2'), 'click', () => switchFormat('v2'));
        listen($('target-select'), 'change', event => {
            state.doc.target.channelId = event.target.value;
            commit();
        });

        listen($('fixtures-btn'), 'click', () => {
            if ($('fixtures-menu').hidden) openFixtures();
            else closeFixtures();
        });
        listen($('fixtures-menu'), 'click', event => {
            const button = event.target.closest('[data-fixture]');
            if (button) loadFixture(button.dataset.fixture);
        });

        listen($('copy-v2'), 'click', openLossDialog);
        listen($('loss-dialog'), 'close', () => {
            if ($('loss-dialog').returnValue === 'confirm') confirmConversion();
        });

        listen($('retry-save'), 'click', saveNow);
        listen($('copy-payload'), 'click', async () => {
            const text = JSON.stringify(D.toPayload(state.doc), null, 2);
            try {
                await navigator.clipboard.writeText(text);
                toast('Payload JSON copied');
            } catch (error) {
                toast('Clipboard is blocked — select the payload text instead');
            }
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
            const primary = D.GUILDS[0];
            primary.id = String(host.dataset.guildId);
            if (host.dataset.guildName) primary.name = host.dataset.guildName;
        }
        host.dataset.embedded = '1';
        delete host.dataset.pane;
        measureTopbar();

        window.NeroProto = debugSurface();
        boot();
        return ctx;
    }

    function destroy() {
        bound.slice().forEach(entry => {
            try { entry[0].removeEventListener(entry[1], entry[2], entry[3]); } catch (error) { /* detached */ }
        });
        bound = [];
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
