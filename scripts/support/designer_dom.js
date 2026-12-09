// ═══════════════════════════════════════════════════════════════
// scripts/support/designer_dom.js — helpers for the Shop Designer DOM.
//
// Every Select Menu owns its own choice list (and the legacy Buttons list is
// separate), so the harnesses need one place that knows how to find a menu,
// its choices, its product picker and its Add choice button. Keeping that here
// means a change to the editor structure fails ONE helper instead of six
// harnesses silently passing against a stale shape.
// ═══════════════════════════════════════════════════════════════
'use strict';

/** The ordered Select Menu elements (#sd-action-menus children). */
function menuList(root) {
    const list = root.querySelector('#sd-action-menus');
    return list ? (list.children || []) : [];
}

/** One Select Menu element. */
function menuItem(root, index) {
    return menuList(root)[index] || null;
}

/** The choice rows a Select Menu owns, in that menu's own order. */
function menuChoices(root, index) {
    const item = menuItem(root, index);
    if (!item) return [];
    const list = item.querySelector('[data-menu-choices="' + index + '"]');
    return list ? (list.children || []).filter(child =>
        child.getAttribute && child.getAttribute('data-choice-product-id') !== null) : [];
}

/** The choice row for one product, anywhere in the editor. */
function choiceRow(root, productId) {
    const items = menuList(root);
    for (let i = 0; i < items.length; i += 1) {
        const found = (menuChoices(root, i) || []).find(node =>
            String(node.getAttribute('data-choice-product-id')) === String(productId));
        if (found) return found;
    }
    return (root.querySelectorAll('[data-action-entry]') || []).find(node =>
        String(node.getAttribute('data-action-product-id')) === String(productId)) || null;
}

/**
 * Every input/select/button belonging to one product's choice row. The row is
 * a <details> whose summary carries the numbering; the editable fields live
 * inside, exactly as before.
 */
function choiceControls(root, productId) {
    const node = choiceRow(root, productId);
    return node ? node.querySelectorAll('input, select, button') : [];
}

/** A per-menu product picker. */
function menuPicker(root, index) {
    const item = menuItem(root, index);
    return item ? item.querySelector('[data-menu-product="' + index + '"]') : null;
}

/** Add the chosen product to one specific menu through its own Add button. */
function addChoice(root, menuIndex, productId) {
    const picker = menuPicker(root, menuIndex);
    if (!picker) return false;
    picker.value = String(productId);
    const item = menuItem(root, menuIndex);
    const button = item.querySelectorAll('button').find(node =>
        node.getAttribute('data-menu-add-choice') === String(menuIndex));
    if (!button) return false;
    // The page binds ONE delegated listener on the menu list (the real DOM
    // bubbles; this double does not), so dispatch there like a browser would.
    root.querySelector('#sd-action-menus').dispatch('click', { target: button });
    return true;
}

/** "Add all remaining" for one menu. */
function addAllChoices(root, menuIndex) {
    const item = menuItem(root, menuIndex);
    if (!item) return false;
    const button = item.querySelectorAll('button').find(node =>
        node.getAttribute('data-menu-add-all') === String(menuIndex));
    if (!button) return false;
    root.querySelector('#sd-action-menus').dispatch('click', { target: button });
    return true;
}

/** The menu's own product <option>s (excluding the prompt) offered by its picker. */
function menuPickerValues(root, menuIndex) {
    const picker = menuPicker(root, menuIndex);
    if (!picker) return [];
    // The page sets the DOM `value` PROPERTY (as it always has for these
    // pickers), so read that first and fall back to the attribute.
    return (picker.children || [])
        .map(option => String(option.value !== undefined && option.value !== null
            ? option.value : option.getAttribute('value')))
        .filter(value => value !== '' && value !== 'null' && value !== 'undefined');
}

/** The menu's visible "n/25 choices" count. */
function menuCount(root, menuIndex) {
    const item = menuItem(root, menuIndex);
    const node = item && item.querySelector('.sd-action-menu-count');
    const match = node && /(\d+)\/(\d+)/.exec(String(node.textContent || ''));
    return match ? Number(match[1]) : -1;
}

/** The local numbering a menu shows for its own choices. */
function menuNumbering(root, menuIndex) {
    return (menuChoices(root, menuIndex) || []).map(node => {
        const span = node.querySelector('.sd-action-index');
        return span ? String(span.textContent || '').replace('.', '') : '';
    });
}

/**
 * Every choice row in document order, each paired with the menu that owns it.
 * This is the order the editor stores entries in (draft.action.entries), so a
 * harness can assert the persisted order without knowing the tree shape.
 */
function allChoices(root) {
    const out = [];
    menuList(root).forEach((item, index) => {
        (menuChoices(root, index) || []).forEach(node => {
            out.push({
                menuIndex: index,
                productId: Number(node.getAttribute('data-choice-product-id')),
                node: node,
            });
        });
    });
    if (!out.length) {
        // Buttons live in the shared ordered list. Read it STRUCTURALLY (one
        // row per list child), exactly like a browser assertion would, so a
        // stale node left behind by a re-render can never inflate the order.
        (root.querySelector('#sd-action-entries').children || []).forEach(row => {
            const node = row.getAttribute && row.getAttribute('data-action-entry') !== null
                ? row : (row.querySelector('[data-action-entry]') || null);
            if (!node) return;
            out.push({
                menuIndex: 0,
                productId: Number(node.getAttribute('data-action-product-id')),
                node: node,
            });
        });
    }
    return out;
}

/** The legacy Buttons row for a product (the shared #sd-action-entries list). */
function buttonRow(root, productId) {
    return (root.querySelector('#sd-action-entries').children || []).map(child =>
        child.querySelector ? (child.getAttribute('data-action-entry') !== null
            ? child : child.querySelector('[data-action-entry]')) : child
    ).find(node => node && String(node.getAttribute('data-action-product-id')) === String(productId)) || null;
}

// ── Editor actions shared by every harness ──────────────────────────────
function isSelectMode(root) {
    const kind = root.querySelector('#sd-action-kind');
    return !!kind && kind.value === 'select_menu';
}

/**
 * Add a product as a choice. Buttons keep the single shared Add button; a
 * Select Menu adds through the menu that owns the choice, so callers say which
 * menu they mean (default: the first one).
 */
function addProduct(root, id, menuIndex) {
    if (!isSelectMode(root)) {
        const select = root.querySelector('#sd-action-product');
        if (!select) return false;
        select.value = String(id);
        root.querySelector('#sd-action-add').dispatch('click');
        return true;
    }
    return addChoice(root, menuIndex || 0, id);
}

/** The element that owns the delegated input/click listeners for a row. */
function listenerContainer(root, node) {
    let cursor = node;
    while (cursor && cursor.getAttribute) {
        if (cursor.getAttribute('data-action-menu') !== null) return root.querySelector('#sd-action-menus');
        cursor = cursor.parentNode;
    }
    return root.querySelector('#sd-action-entries');
}

/** One editable field of one choice row. */
function field(root, productId, name) {
    const row = choiceRow(root, productId);
    if (!row) return null;
    return (row.querySelectorAll('input, select') || []).find(node =>
        node.getAttribute('data-action-field') === name) || null;
}

/** Type into a choice field, routed to the list that owns the row. */
function setField(root, productId, name, value) {
    const input = field(root, productId, name);
    if (!input) return false;
    input.value = value;
    listenerContainer(root, input).dispatch('input', { target: input });
    return true;
}

/** Toggle a choice's checkbox (for example inline pricing), routed to the
 *  list that owns the row so the delegated handler sees the right entry. */
function setChoiceChecked(root, productId, name, checked) {
    const input = field(root, productId, name);
    if (!input) return false;
    input.checked = checked === true;
    listenerContainer(root, input).dispatch('input', { target: input });
    return true;
}

/** Press one of a choice row's own controls (up / down / remove). */
function pressOperation(root, productId, operation) {
    const row = choiceRow(root, productId);
    if (!row) return false;
    const button = (row.querySelectorAll('button') || []).find(node =>
        node.getAttribute('data-action-operation') === operation);
    if (!button) return false;
    listenerContainer(root, button).dispatch('click', { target: button });
    return true;
}

/** The ordered product ids of every configured choice. */
function entryIds(root) {
    return allChoices(root).map(choice => choice.productId);
}

module.exports = {
    isSelectMode, addProduct, listenerContainer, field, setField,
    pressOperation, entryIds,
    menuList, menuItem, menuChoices, choiceRow, choiceControls, menuPicker,
    addChoice, addAllChoices, menuPickerValues, menuCount, menuNumbering,
    allChoices, buttonRow, setChoiceChecked, setField,
};
