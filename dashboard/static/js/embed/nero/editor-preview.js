/* ═══════════════════════════════════════════════════════════════
   Prototype preview — renders ONLY the serialized payload.

   Input:  { payload, mode, attachmentUrls }
   Output: DOM mounted under the given node.

   The preview deliberately knows nothing about the editor model, so a
   block that serializes wrongly is visible here immediately. It is an
   approximation of Discord's client (spacing, fonts, exact bubble chrome),
   which the UI states in the pane header.
   ═══════════════════════════════════════════════════════════════ */
(function (root) {
    'use strict';

    const md = root.NERO && root.NERO.embed && root.NERO.embed.discordMarkdown;
    const VS = { 1: 'blurple', 2: 'gray', 3: 'green', 4: 'red' };

    function h(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function mediaNode(url, attachmentUrls, className, alt) {
        const box = h('div', className);
        if (!url) {
            box.appendChild(h('span', 'media-empty', alt || 'No image'));
            return box;
        }
        const resolved = attachmentUrls && attachmentUrls[url] ? attachmentUrls[url] : url;
        if (/^(https?:|blob:|data:)/i.test(resolved)) {
            const img = document.createElement('img');
            img.src = resolved;
            img.alt = alt || '';
            img.loading = 'lazy';
            img.addEventListener('error', () => {
                box.textContent = '';
                box.appendChild(h('span', 'media-empty', alt || 'Image unavailable'));
            });
            box.appendChild(img);
        } else {
            box.appendChild(h('span', 'media-empty', alt || 'Image reference'));
        }
        return box;
    }

    // Role and channel names for <@&id> and <#id>. Set by render() for the
    // duration of one synchronous render, like the spoiler set below; an id that
    // is not listed still shows as its id, exactly as before.
    let currentLookups = {};

    // The shared markdown module writes a role colour straight into a style
    // attribute, so only a plain #rrggbb may get through; names stay text.
    function cleanLookups(lookups) {
        const clean = { roles: {}, channels: {} };
        if (!lookups) return clean;
        Object.keys(lookups.roles || {}).forEach(id => {
            const role = lookups.roles[id] || {};
            clean.roles[id] = {
                name: String(role.name == null ? id : role.name),
                color: /^#[0-9a-f]{6}$/i.test(role.color || '') ? role.color : null,
            };
        });
        Object.keys(lookups.channels || {}).forEach(id => {
            const channel = lookups.channels[id] || {};
            clean.channels[id] = { name: String(channel.name == null ? id : channel.name) };
        });
        return clean;
    }

    function renderMarkup(text, context) {
        if (!text) return '';
        if (md) return renderTimes(md.render(text, { context: context, lookups: currentLookups }).html);
        return String(text).replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
    }

    // Spoilers are not part of the shared markdown module (and it stays
    // untouched). The prototype wraps ||…|| on text nodes after rendering,
    // so markup and URLs are never rewritten, and the preview can reveal it.
    let revealedSpoilers = new Set();

    function applySpoilers(container) {
        if (!container || !document.createTreeWalker) return container;
        const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, null);
        const nodes = [];
        while (walker.nextNode()) nodes.push(walker.currentNode);
        nodes.forEach(node => {
            const text = node.nodeValue || '';
            if (text.indexOf('||') === -1) return;
            const parent = node.parentNode;
            if (!parent) return;
            if (parent.closest && parent.closest('code, pre, .dc-spoiler')) return;
            const parts = text.split('||');
            if (parts.length < 3) return;
            const frag = document.createDocumentFragment();
            parts.forEach((part, index) => {
                if (!part) return;
                if (index % 2 === 1) {
                    const span = document.createElement('span');
                    span.className = 'dc-spoiler' + (revealedSpoilers.has(part) ? ' is-revealed' : '');
                    span.dataset.spoilerKey = part;
                    span.textContent = part;
                    span.tabIndex = 0;
                    span.setAttribute('role', 'button');
                    span.setAttribute('aria-label', 'Spoiler — activate to reveal');
                    frag.appendChild(span);
                } else {
                    frag.appendChild(document.createTextNode(part));
                }
            });
            parent.replaceChild(frag, node);
        });
        return container;
    }

    function renderContent(text) {
        const node = h('div', 'dc-content');
        node.innerHTML = renderMarkup(text, 'content');
        return applySpoilers(node);
    }

    // Components V2 text displays accept Discord's full markdown, including
    // the #/##/### headings and -# subtext that message content does not.
    // The shared discord-markdown module (unchanged, also used by the shop
    // designer) only implements the content subset, so the prototype adds
    // the block-level pass here instead of editing shared code.
    function renderTextDisplayMarkup(text) {
        const lines = String(text == null ? '' : text).split('\n');
        const blocks = [];
        let paragraph = [];
        const flush = () => {
            if (!paragraph.length) return;
            const value = paragraph.join('\n');
            blocks.push('<div class="dc-para">' + renderMarkup(value, 'content') + '</div>');
            paragraph = [];
        };
        lines.forEach(line => {
            const heading = line.match(/^(#{1,3})\s+(.*)$/);
            const subtext = line.match(/^\s*-#\s+(.*)$/);
            if (heading) {
                flush();
                const level = heading[1].length;
                blocks.push('<div class="dc-h' + level + '">' +
                    renderMarkup(heading[2], 'title') + '</div>');
            } else if (subtext) {
                flush();
                blocks.push('<div class="dc-subtext">' + renderMarkup(subtext[1], 'footer') + '</div>');
            } else {
                paragraph.push(line);
            }
        });
        flush();
        return blocks.join('');
    }

    // <t:unix:style> as Discord shows it, in the viewer's locale. Left alone
    // inside code, where Discord does not render it either.
    const TIME_STYLES = {
        t: { timeStyle: 'short' }, T: { timeStyle: 'medium' },
        d: { dateStyle: 'short' }, D: { dateStyle: 'long' },
        f: { dateStyle: 'long', timeStyle: 'short' }, F: { dateStyle: 'full', timeStyle: 'short' },
    };
    const UNITS = [['year', 31536000], ['month', 2592000], ['day', 86400], ['hour', 3600], ['minute', 60], ['second', 1]];

    function formatTime(unix, style) {
        const date = new Date(unix * 1000);
        if (isNaN(date.getTime())) return null;
        if (style === 'R') {
            const delta = unix - Date.now() / 1000;
            const unit = UNITS.find(u => Math.abs(delta) >= u[1]) || UNITS[5];
            return new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' }).format(Math.round(delta / unit[1]), unit[0]);
        }
        return new Intl.DateTimeFormat(undefined, TIME_STYLES[style || 'f']).format(date);
    }

    function renderTimes(html) {
        return html.split(/(<(?:code|pre)\b[\s\S]*?<\/(?:code|pre)>)/).map((part, i) => i % 2 ? part :
            part.replace(/&lt;t:(-?\d{1,13})(?::([tTdDfFR]))?&gt;/g, (match, unix, style) => {
                const text = formatTime(Number(unix), style);
                return text === null ? match : '<span class="eb-mention">' + text.replace(/[<>&]/g, '') + '</span>';
            })).join('');
    }

    // A timestamp is stored as ISO text; show it the way Discord does
    // ("28 December 2026 14:05") and fall back to what was typed.
    function stamp(value) {
        if (!value) return '';
        const date = new Date(String(value));
        if (isNaN(date.getTime())) return String(value);
        return date.toLocaleString(undefined, {
            day: 'numeric', month: 'long', year: 'numeric',
            hour: '2-digit', minute: '2-digit',
        });
    }

    function renderEmbed(embed, attachmentUrls) {
        const card = h('div', 'dc-embed');
        if (typeof embed.color === 'number') {
            card.style.borderLeftColor = '#' + embed.color.toString(16).padStart(6, '0');
        }
        const body = h('div', 'dc-embed-body');
        if (embed.author) {
            const author = h('div', 'dc-embed-author');
            if (embed.author.icon_url) author.appendChild(mediaNode(embed.author.icon_url, attachmentUrls, 'dc-avatar xs'));
            author.appendChild(h('span', null, embed.author.name || ''));
            body.appendChild(author);
        }
        if (embed.title) {
            const title = h('div', embed.url ? 'dc-embed-title linked' : 'dc-embed-title');
            title.innerHTML = renderMarkup(String(embed.title), 'title');
            if (embed.url) title.title = embed.url;
            body.appendChild(title);
        }
        if (embed.description) {
            const description = h('div', 'dc-embed-desc');
            description.innerHTML = renderMarkup(String(embed.description), 'description');
            body.appendChild(description);
        }
        if (embed.fields && embed.fields.length) {
            const grid = h('div', 'dc-fields');
            embed.fields.forEach(field => {
                const cell = h('div', field.inline ? 'dc-field inline' : 'dc-field');
                const name = h('div', 'dc-field-name');
                name.innerHTML = renderMarkup(String(field.name || ''), 'fieldName');
                const value = h('div', 'dc-field-value');
                value.innerHTML = renderMarkup(String(field.value || ''), 'fieldValue');
                cell.appendChild(name);
                cell.appendChild(value);
                grid.appendChild(cell);
            });
            body.appendChild(grid);
        }
        if (embed.image && embed.image.url) body.appendChild(mediaNode(embed.image.url, attachmentUrls, 'dc-image', 'Image'));
        if (embed.thumbnail && embed.thumbnail.url) {
            card.appendChild(mediaNode(embed.thumbnail.url, attachmentUrls, 'dc-thumb', 'Thumbnail'));
        }
        if (embed.footer || embed.timestamp) {
            const footer = h('div', 'dc-embed-footer');
            if (embed.footer && embed.footer.icon_url) {
                footer.appendChild(mediaNode(embed.footer.icon_url, attachmentUrls, 'dc-avatar xs'));
            }
            const text = (embed.footer && embed.footer.text) || '';
            if (text) footer.appendChild(h('span', null, text));
            const when = stamp(embed.timestamp);
            if (when) {
                if (text) footer.appendChild(h('span', 'dc-dot', ' • '));
                footer.appendChild(h('span', 'dc-stamp', when));
            }
            body.appendChild(footer);
        }
        card.appendChild(body);
        return card;
    }

    // Preview controls answer a click locally. They never POST, never
    // navigate, and are annotated so the controller can explain what the
    // real bot would do.
    function renderButton(comp) {
        const button = h('button', 'dc-button style-' + (VS[comp.style] || 'blurple'));
        button.type = 'button';
        button.dataset.neItem = 'button';
        if (comp.custom_id) button.dataset.customId = comp.custom_id;
        if (comp.url) button.dataset.neUrl = comp.url;
        if (comp.emoji) {
            const emoji = h('span', 'dc-button-emoji');
            emoji.textContent = comp.emoji.name || '';
            button.appendChild(emoji);
        }
        // The label may be a long Arabic channel name; ellipsis in CSS, the
        // whole text in the title, and the browser picks the direction.
        const label = h('span', null, comp.label || 'Button');
        label.setAttribute('dir', 'auto');
        button.title = comp.label || 'Button';
        button.appendChild(label);
        return button;
    }

    function renderSelect(comp) {
        const select = h('button', 'dc-select');
        select.type = 'button';
        select.dataset.neItem = 'select';
        if (comp.custom_id) select.dataset.customId = comp.custom_id;
        const placeholder = h('span', 'dc-select-placeholder', comp.placeholder || 'Make a selection');
        placeholder.setAttribute('dir', 'auto');
        select.appendChild(placeholder);
        select.appendChild(h('span', 'dc-select-caret', '▾'));
        const count = (comp.options || []).length;
        const suffix = count + ' option' + (count === 1 ? '' : 's');
        select.title = (comp.placeholder || 'Make a selection') + ' · ' + suffix;
        return select;
    }

    function renderActionRow(row) {
        const wrap = h('div', 'dc-row');
        (row.components || []).forEach(comp => {
            if (comp.type === 2) wrap.appendChild(renderButton(comp));
            else if (comp.type === 3) wrap.appendChild(renderSelect(comp));
        });
        return wrap;
    }

    function renderTextDisplay(node) {
        const el = h('div', 'dc-text');
        el.innerHTML = renderTextDisplayMarkup(node.content);
        return applySpoilers(el);
    }

    function renderSeparator(node) {
        const wrap = h('div', 'dc-sep-wrap ' + (node.spacing === 2 ? 'large' : 'small'));
        if (node.divider) wrap.appendChild(h('div', 'dc-sep'));
        return wrap;
    }

    function renderMediaGallery(node, attachmentUrls) {
        const grid = h('div', 'dc-gallery');
        (node.items || []).forEach((item, index) => {
            const url = item.media && item.media.url;
            const cell = mediaNode(url, attachmentUrls, 'dc-gallery-item', 'Image ' + (index + 1));
            if (item.description) cell.title = item.description;
            grid.appendChild(cell);
        });
        return grid;
    }

    function renderAccessory(accessory, attachmentUrls) {
        if (!accessory) return null;
        if (accessory.type === 11) {
            return mediaNode(accessory.media && accessory.media.url, attachmentUrls, 'dc-thumb section-thumb', 'Thumbnail');
        }
        if (accessory.type === 2) {
            const wrap = h('div', 'dc-section-accessory');
            wrap.appendChild(renderButton(accessory));
            return wrap;
        }
        return null;
    }

    function renderSection(node, attachmentUrls) {
        const section = h('div', 'dc-section');
        const texts = h('div', 'dc-section-text');
        (node.components || []).forEach(child => {
            if (child.type === 10) texts.appendChild(renderTextDisplay(child));
        });
        section.appendChild(texts);
        const accessory = renderAccessory(node.accessory, attachmentUrls);
        if (accessory) section.appendChild(accessory);
        return section;
    }

    function renderContainer(node, attachmentUrls) {
        const box = h('div', 'dc-container');
        if (typeof node.accent_color === 'number') {
            box.style.setProperty('--dc-accent', '#' + node.accent_color.toString(16).padStart(6, '0'));
        }
        if (node.spoiler) {
            // A spoiler container hides its contents behind a shield; the
            // preview reveals it in place, and never reloads.
            box.classList.add('dc-container-spoiler');
            const shield = h('button', 'dc-spoiler-shield', 'Spoiler · tap to reveal');
            shield.type = 'button';
            shield.setAttribute('aria-label', 'Reveal spoiler contents');
            box.appendChild(shield);
        }
        (node.components || []).forEach(child => {
            const rendered = renderV2Node(child, attachmentUrls);
            if (rendered) box.appendChild(rendered);
        });
        return box;
    }

    function renderCollapsible(node, attachmentUrls) {
        const box = document.createElement('div');
        (node.items || []).forEach(item => {
            const details = document.createElement('details');
            details.className = 'dc-collapsible';
            details.open = !!item.expanded;
            const summary = document.createElement('summary');
            summary.textContent = item.label || 'Details';
            details.appendChild(summary);
            (item.components || []).forEach(child => {
                const rendered = renderV2Node(child, attachmentUrls);
                if (rendered) details.appendChild(rendered);
            });
            box.appendChild(details);
        });
        return box;
    }

    function renderV2Node(node, attachmentUrls) {
        switch (node.type) {
            case 1: return renderActionRow(node);
            case 9: return renderSection(node, attachmentUrls);
            case 10: return renderTextDisplay(node);
            case 12: return renderMediaGallery(node, attachmentUrls);
            case 14: return renderSeparator(node);
            case 17: return renderContainer(node, attachmentUrls);
            case 24: return renderCollapsible(node, attachmentUrls);
            default: return null;
        }
    }

    function renderAttachments(payload, attachmentUrls) {
        const files = payload.attachments || [];
        if (!files.length) return null;
        const list = h('div', 'dc-files');
        files.forEach(file => {
            const chip = h('div', 'dc-file');
            const url = attachmentUrls && attachmentUrls[file.filename];
            if (url && /^image\//.test((file.mime || '')) ) {
                chip.appendChild(mediaNode(file.filename, attachmentUrls, 'dc-file-thumb', ''));
            }
            chip.appendChild(h('span', 'dc-file-name', file.filename));
            list.appendChild(chip);
        });
        return list;
    }

    function render(mount, payload, options) {
        options = options || {};
        const attachmentUrls = options.attachmentUrls || {};
        // Revealed spoilers survive a re-render (an autosave re-renders the
        // preview; a spoiler the reader opened must stay open).
        revealedSpoilers = options.revealed instanceof Set ? options.revealed : new Set();
        currentLookups = cleanLookups(options.lookups);
        mount.textContent = '';
        const message = h('div', 'dc-message');

        const avatar = h('div', 'dc-avatar');
        avatar.textContent = 'N';
        const body = h('div', 'dc-message-body');
        const header = h('div', 'dc-message-head');
        header.appendChild(h('span', 'dc-username', 'Nero'));
        const bot = h('span', 'dc-bot-tag', 'APP');
        header.appendChild(bot);
        header.appendChild(h('span', 'dc-time', 'Today at 12:00'));
        body.appendChild(header);

        if (payload.content) body.appendChild(renderContent(payload.content));
        (payload.embeds || []).forEach(embed => body.appendChild(renderEmbed(embed, attachmentUrls)));

        const isV2 = (Number(payload.flags) & 32768) === 32768;
        if (isV2) {
            (payload.components || []).forEach(node => {
                const rendered = renderV2Node(node, attachmentUrls);
                if (rendered) body.appendChild(rendered);
            });
        } else {
            (payload.components || []).forEach(row => body.appendChild(renderActionRow(row)));
        }

        const files = renderAttachments(payload, attachmentUrls);
        if (files) body.appendChild(files);

        message.appendChild(avatar);
        message.appendChild(body);
        mount.appendChild(message);

        mount.dataset.payloadHash = hash(JSON.stringify(payload));
        mount.dataset.componentCount = String(countComponents(payload));
    }

    function countComponents(payload) {
        let count = 0;
        function walk(node) {
            if (!node || typeof node !== 'object') return;
            count += 1;
            (node.components || []).forEach(walk);
            (node.items || []).forEach(item => (item.components || []).forEach(walk));
            if (node.accessory) walk(node.accessory);
        }
        (payload.components || []).forEach(walk);
        return count;
    }

    // Small, non-cryptographic hash: the test asserts the preview's source
    // payload equals the current payload without shipping a crypto lib.
    function hash(text) {
        let h1 = 0x811c9dc5;
        for (let i = 0; i < text.length; i += 1) {
            h1 ^= text.charCodeAt(i);
            h1 = Math.imul(h1, 0x01000193) >>> 0;
        }
        return h1.toString(16);
    }

    root.NeroPreview = { render: render, hash: hash, countComponents: countComponents };
})(window);
