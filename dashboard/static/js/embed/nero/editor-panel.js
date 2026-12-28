/* ═══════════════════════════════════════════════════════════════
   Nero message editor — ONE floating-panel system.

   Every transient surface (the + Add menu, the ⋯ menu, the emoji
   picker, the mention picker) opens through this module:

     · Desktop: a popover anchored to its button. No backdrop, it
       flips above/below, shifts inside the viewport, and is kept
       OUT of the focused field's rectangle (it is positioned into
       the free band above or below the field, never over it).
     · Phone: a bottom sheet capped at 45% of the VISUAL viewport
       (window.visualViewport, so an on-screen keyboard shrinks it),
       scrolling inside itself, with the field scrolled clear of it.

   Closing: outside tap, Escape, or Back (one history entry per
   open). The panel never takes focus on its own — the caller decides
   whether to focus a search box (desktop yes, phone no, because that
   would raise the keyboard over the sheet).

   The module is geometry only. It never reads the document model and
   never inserts text; editor-app.js owns the caret and the payload.
   ═══════════════════════════════════════════════════════════════ */
(function (root) {
    'use strict';

    let shadow = null;      // the editor's shadow root
    let hostEl = null;      // light-DOM host (carries --ne-vv-* vars)
    let portal = null;      // where panels actually live
    let observer = null;
    let tracked = false;
    let ignorePop = false;   // one popstate caused by close(), not by Back

    const open = {
        id: null,
        el: null,
        anchor: null,
        fieldRect: null,
        pushed: false,
        popped: false,
    };

    const MARGIN = 8;
    const MIN_PANEL = 132;      // px of usable panel height before we search elsewhere

    function panelEl(id) {
        return shadow ? shadow.getElementById(id) : null;
    }

    function vv() {
        const v = window.visualViewport;
        return {
            height: (v && v.height) || window.innerHeight,
            top: (v && v.offsetTop) || 0,
            width: (v && v.width) || window.innerWidth,
        };
    }

    function isPhone() {
        return window.matchMedia('(max-width: 980px)').matches;
    }

    // Publish the visual viewport so CSS (sheets, the writing toolbar) can
    // sit next to the keyboard instead of under it.
    function publishViewport() {
        if (!hostEl) return;
        const v = vv();
        hostEl.style.setProperty('--ne-vv-h', Math.round(v.height) + 'px');
        hostEl.style.setProperty('--ne-vv-top', Math.round(v.top) + 'px');
        hostEl.style.setProperty('--ne-vv-bottom',
            Math.max(0, Math.round(window.innerHeight - (v.top + v.height))) + 'px');
    }

    function rectOf(el) {
        return el ? el.getBoundingClientRect() : null;
    }

    function intersects(a, b) {
        if (!a || !b) return false;
        return a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
    }

    function hideAll() {
        if (!shadow) return;
        shadow.querySelectorAll('[data-panel]').forEach(el => {
            if (el.hidden) return;
            el.hidden = true;
            el.classList.remove('is-open');
            el.removeAttribute('data-open');
            const anchor = el.dataset.anchor ? shadow.getElementById(el.dataset.anchor) : null;
            if (anchor) anchor.setAttribute('aria-expanded', 'false');
        });
        if (hostEl) hostEl.classList.remove('is-picking');
        if (hostEl) hostEl.style.removeProperty('--ne-sheet-h');
    }

    function close(options) {
        options = options || {};
        if (!open.id) return;
        const wasPushed = open.pushed;
        const popped = open.popped;
        open.id = null;
        open.el = null;
        open.anchor = null;
        open.fieldRect = null;
        open.pushed = false;
        open.popped = false;
        hideAll();
        if (observer) {
            observer.disconnect();
            observer = null;
        }
        if (wasPushed && !popped && options.history !== false) {
            // Remove the entry we added, so Back does not need two presses.
            // The resulting popstate belongs to THIS close: without the flag
            // it would arrive after the next panel opened and shut it again
            // (open one menu while another is open and it flashed closed).
            ignorePop = true;
            try { history.back(); } catch (error) { ignorePop = false; }
        }
    }

    function placeSheet(el) {
        const v = vv();
        const maxH = Math.max(160, Math.round(v.height * 0.45));
        el.style.position = 'fixed';
        el.style.left = '0px';
        el.style.right = '0px';
        el.style.width = 'auto';
        el.style.top = 'auto';
        el.style.bottom = Math.max(0, window.innerHeight - (v.top + v.height)) + 'px';
        el.style.maxHeight = Math.min(maxH, v.height - MARGIN) + 'px';
        el.style.maxWidth = 'none';
        if (hostEl) hostEl.style.setProperty('--ne-sheet-h',
            Math.min(el.offsetHeight || maxH, maxH) + 'px');
    }

    function placePopover(el, anchor, fieldRect) {
        const v = vv();
        const viewport = { left: MARGIN, right: v.width - MARGIN, top: MARGIN, bottom: v.height - MARGIN };
        el.style.bottom = 'auto';
        el.style.maxHeight = '';
        el.style.maxWidth = Math.min(380, v.width - MARGIN * 2) + 'px';
        el.style.width = 'max-content';

        // Measure with the panel visible but off-screen, so its real size is
        // known before deciding where it goes.
        el.style.visibility = 'hidden';
        el.style.left = '0px';
        el.style.top = '0px';
        const size = { width: Math.min(el.offsetWidth || 320, v.width - MARGIN * 2),
            height: el.offsetHeight || 240 };
        el.style.width = size.width + 'px';

        const a = rectOf(anchor) || { left: MARGIN, right: MARGIN + 1, top: MARGIN, bottom: MARGIN + 1 };
        let left = a.left;
        if (left + size.width > viewport.right) left = viewport.right - size.width;
        if (left < viewport.left) left = viewport.left;

        const below = { top: a.bottom + MARGIN, bottom: viewport.bottom };
        const above = { top: viewport.top, bottom: a.top - MARGIN };

        // Candidate bands, best first: between the anchor and the field,
        // then the larger free side of the field, then plain below/above.
        const bands = [];
        if (fieldRect) {
            if (a.bottom <= fieldRect.top) {
                bands.push({ top: a.bottom + MARGIN, bottom: fieldRect.top - MARGIN });
            }
            if (a.top >= fieldRect.bottom) {
                bands.push({ top: fieldRect.bottom + MARGIN, bottom: a.top - MARGIN });
            }
            bands.push({ top: fieldRect.bottom + MARGIN, bottom: viewport.bottom });
            bands.push({ top: viewport.top, bottom: fieldRect.top - MARGIN });
        }
        bands.push(below, above);

        let band = null;
        for (let i = 0; i < bands.length; i += 1) {
            const candidate = bands[i];
            if (candidate.bottom - candidate.top >= Math.min(size.height, MIN_PANEL)) {
                band = candidate;
                break;
            }
        }
        if (!band) {
            band = (below.bottom - below.top) >= (above.bottom - above.top) ? below : above;
        }

        const available = Math.max(MIN_PANEL, band.bottom - band.top);
        const height = Math.min(size.height, available);
        let top = band === above ? band.bottom - height : band.top;
        // When the band is between the anchor and the field, hug the anchor.
        if (fieldRect && band.top >= a.bottom - 0.5 && band.bottom <= fieldRect.top) {
            top = band.top;
        } else if (fieldRect && band.bottom <= a.top && band.top >= fieldRect.bottom) {
            top = band.bottom - height;
        }
        top = Math.max(viewport.top, Math.min(top, viewport.bottom - height));

        const rect = { left: left, top: top, right: left + size.width, bottom: top + height };

        // Last resort: if the chosen band still touches the field, take the
        // side with more room and shrink the panel into it.
        if (intersects(rect, fieldRect)) {
            const free = fieldRect.top - viewport.top > viewport.bottom - fieldRect.bottom
                ? { top: viewport.top, bottom: fieldRect.top - MARGIN }
                : { top: fieldRect.bottom + MARGIN, bottom: viewport.bottom };
            // Never trade "on screen" for "off the field": a short panel that
            // scrolls inside itself beats one that hides the text.
            const h = Math.max(24, free.bottom - free.top);
            rect.top = free.top;
            rect.bottom = free.top + Math.min(size.height, h);
        }

        el.style.left = Math.round(rect.left) + 'px';
        el.style.top = Math.round(rect.top) + 'px';
        el.style.maxHeight = Math.round(rect.bottom - rect.top) + 'px';
        el.style.visibility = '';
    }

    function layout() {
        if (!open.id || !open.el) return;
        publishViewport();
        if (isPhone()) {
            placeSheet(open.el);
        } else {
            placePopover(open.el, open.anchor, open.fieldRect ? open.fieldRect() : null);
        }
        if (hostEl) {
            hostEl.style.setProperty('--ne-panel-h', Math.round(open.el.offsetHeight || 0) + 'px');
        }
    }

    function show(id, options) {
        options = options || {};
        if (!shadow) return null;
        const el = panelEl(id);
        if (!el) return null;
        if (open.id === id) {
            layout();
            return el;
        }
        // Switching straight from one panel to another keeps the single
        // history entry that was pushed for the first one: pushing a second
        // entry (or popping the first) is what used to send Back past the
        // page, or close the panel that had just opened.
        const wasPushed = !!open.id && open.pushed;
        if (open.id) close({ history: false });

        hideAll();
        open.id = id;
        open.el = el;
        open.anchor = options.anchor || (el.dataset.anchor ? shadow.getElementById(el.dataset.anchor) : null);
        open.fieldRect = options.fieldRect || null;
        open.pushed = false;
        open.popped = false;

        el.hidden = false;
        el.classList.add('is-open');
        el.classList.toggle('is-sheet', isPhone());
        el.classList.toggle('is-popover', !isPhone());
        el.setAttribute('data-open', '1');
        el.style.visibility = 'hidden';
        if (open.anchor) open.anchor.setAttribute('aria-expanded', 'true');
        if (hostEl) hostEl.classList.add('is-picking');

        layout();
        el.style.visibility = '';

        if (window.ResizeObserver) {
            observer = new ResizeObserver(() => layout());
            observer.observe(el);
        }
        open.pushed = wasPushed;
        if (!open.pushed) {
            try {
                history.pushState({ neroPanel: id }, '');
                open.pushed = true;
            } catch (error) {
                open.pushed = false;
            }
        }
        return el;
    }

    function current() {
        return open.id;
    }

    function isOpen(id) {
        return open.id === id;
    }

    // Keep whatever is open glued to its anchor while the page moves.
    function track() {
        if (tracked) return;
        tracked = true;
        const relayout = () => { if (open.id) layout(); };
        window.addEventListener('scroll', relayout, { passive: true, capture: true });
        window.addEventListener('resize', relayout);
        if (window.visualViewport) {
            window.visualViewport.addEventListener('resize', relayout);
            window.visualViewport.addEventListener('scroll', relayout);
        }
        window.addEventListener('popstate', () => {
            if (ignorePop) {
                ignorePop = false;
                return;
            }
            if (open.id) {
                open.popped = true;
                close({ history: false });
            }
        });
        document.addEventListener('pointerdown', event => {
            if (!open.id) return;
            const path = event.composedPath ? event.composedPath() : [];
            if (path.indexOf(open.el) !== -1) return;
            if (open.anchor && path.indexOf(open.anchor) !== -1) return;
            // Another menu trigger: let its click switch panels. Closing here
            // would spend the one history entry on a press that then opens
            // a second panel, and Back would leave the page.
            const trigger = path.find(node => node && node.getAttribute &&
                node.getAttribute('aria-haspopup') === 'true');
            if (trigger) return;
            close();
        }, true);
        document.addEventListener('keydown', event => {
            if (event.key === 'Escape' && open.id) {
                event.stopPropagation();
                close();
            }
        }, true);
    }

    function mount(shadowRoot, host) {
        shadow = shadowRoot;
        hostEl = host;
        // Panels move to a portal of their own. One of their natural parents
        // (the sticky header) carries backdrop-filter, which turns every
        // position:fixed descendant into a child of that header; the sheet
        // then hangs off the top of the screen instead of the bottom.
        portal = shadow.getElementById('ne-panel-portal');
        if (!portal) {
            portal = shadow.ownerDocument.createElement('div');
            portal.id = 'ne-panel-portal';
            portal.style.cssText = 'position:fixed;inset:0;z-index:60;pointer-events:none;';
            shadow.appendChild(portal);
        }
        shadow.querySelectorAll('[data-panel]').forEach(el => {
            if (el.parentElement !== portal) portal.appendChild(el);
        });
        // The editor scrolls the field clear of the sheet itself. Browser
        // scroll anchoring would fight that by re-adjusting the scroll when
        // the writing-mode chrome disappears, so it is off for this page.
        try { document.documentElement.style.overflowAnchor = 'none'; } catch (error) { /* older engine */ }
        publishViewport();
        track();
    }

    root.NeroPanel = {
        mount: mount,
        show: show,
        close: close,
        layout: layout,
        current: current,
        isOpen: isOpen,
        publishViewport: publishViewport,
        isPhone: isPhone,
    };
})(window);
