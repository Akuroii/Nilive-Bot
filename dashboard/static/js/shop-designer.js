/* Shop Designer — Region A roster and Region B presentation editor.
   Presentation edits remain in-memory and are isolated from products[]. */
window.NERO = window.NERO || {};

(function (NERO) {
    'use strict';

    var CATALOG_URL = '/api/shop-publisher/catalog';
    var CATEGORIES_URL = '/api/shop-publisher/categories';
    var TEMPLATE_URL = '/api/embedbuilder/template/';
    var PREVIEW_URL = '/api/shop-publisher/preview';
    var DESIGNS_URL = '/api/shop-publisher/designs';
    var EMOJI_PREPARE_URL = '/api/shop-publisher/emojis/prepare';
    var EMOJI_RECONCILE_URL = '/api/shop-publisher/emojis/reconcile';
    var EMOJI_DELETE_URL = '/api/shop-publisher/emojis/delete-duplicate';

    function make(doc, tag, className, text) {
        var node = doc.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function clear(node) {
        while (node.firstChild) node.removeChild(node.firstChild);
    }

    function categoryName(category) {
        return (category.emoji ? category.emoji + ' ' : '') +
            (category.name || ('#' + category.id));
    }

    function formatProductMeta(product) {
        var fields = [];
        fields.push('Type: ' + (product.type || 'other'));
        if (product.price_diamonds !== null && product.price_diamonds !== undefined) fields.push('Diamonds: ' + product.price_diamonds);
        // Zero charge reads as Free, never "Coins: 0" — the same rule the
        // /shop page, the admin catalog table and the publisher use.
        if (product.price === 0 && !(product.price_diamonds > 0)) fields.push('Free');
        else if (product.price !== null && product.price !== undefined) fields.push('Coins: ' + product.price);
        fields.push(product.max_stock === null || product.max_stock === undefined ? 'Stock: unlimited' :
            'Stock: ' + (product.current_stock == null ? 0 : product.current_stock) + '/' + product.max_stock);
        if (product.prestige_tier !== null && product.prestige_tier !== undefined) fields.push('Prestige tier: ' + product.prestige_tier);
        fields.push(product.enabled === 0 || product.enabled === false ? 'Disabled' : 'Enabled');
        return fields;
    }

    NERO.definePage('shop-designer', {
        init: function (root, ctx) {
            var doc = root.ownerDocument || document;
            var categorySelect = root.querySelector('#sd-category');
            // M4: compact category management inside the Product Catalog area.
            var categoryNameInput = root.querySelector('#sd-category-name');
            var categoryEmojiInput = root.querySelector('#sd-category-emoji');
            var categoryEnabledInput = root.querySelector('#sd-category-enabled');
            var categorySaveButton = root.querySelector('#sd-category-save');
            var categoryCancelButton = root.querySelector('#sd-category-cancel');
            var categoryStatusEl = root.querySelector('#sd-category-status');
            var categoryList = root.querySelector('#sd-category-list');
            var available = root.querySelector('#sd-available');
            var rosterList = root.querySelector('#sd-roster');
            var rosterEmpty = root.querySelector('#sd-roster-empty');
            var rosterCount = root.querySelector('#sd-roster-count');
            var continuePresentation = root.querySelector('#sd-continue-presentation');
            var emojiPrepareSelected = root.querySelector('#sd-emoji-prepare-selected');
            var emojiPrepareAll = root.querySelector('#sd-emoji-prepare-all');
            var emojiReconcile = root.querySelector('#sd-emoji-reconcile');
            var emojiRetryUncertain = root.querySelector('#sd-emoji-retry-uncertain');
            var emojiStatus = root.querySelector('#sd-emoji-status');
            var emojiResults = root.querySelector('#sd-emoji-results');
            var catalogStatus = root.querySelector('#sd-catalog-status');
            var statusLine = root.querySelector('#sd-status');
            var templateSelect = root.querySelector('#sd-template');
            var modeSelect = root.querySelector('#sd-mode');
            var railMount = root.querySelector('#sd-embed-rail');
            var inspectorMount = root.querySelector('#sd-embed-inspector');
            var validationLine = root.querySelector('#sd-validation');
            var actionKindSelect = root.querySelector('#sd-action-kind');
            var actionSourceSelect = root.querySelector('#sd-action-source');
            var actionSourceLabel = root.querySelector('#sd-action-source-label');
            var actionSourceHint = root.querySelector('#sd-action-source-hint');
            var modeHint = root.querySelector('#sd-mode-hint');
            var designCheckStatus = root.querySelector('#sd-design-check-status');
            var actionProductSelect = root.querySelector('#sd-action-product');
            var actionEntryLabel = root.querySelector('#sd-action-entry-label');
            var actionAddButton = root.querySelector('#sd-action-add');
            var actionTitle = root.querySelector('#sd-action-title');
            var actionHelp = root.querySelector('#sd-action-help');
            var actionOptionRootRow = root.querySelector('#sd-action-option-root-row');
            var actionOptionRootSelect = root.querySelector('#sd-action-option-root');
            var actionSelectSettings = root.querySelector('#sd-action-select-settings');
            var actionAddMenuButton = root.querySelector('#sd-action-add-menu');
            var actionMenuSettingsList = root.querySelector('#sd-action-menus');
            var actionMenuCountLabel = root.querySelector('#sd-action-menu-count');
            var actionButtonRow = root.querySelector('#sd-action-button-row');
            var actionMenuHint = root.querySelector('#sd-action-menu-hint');
            var actionRequireConfirmation = root.querySelector('#sd-action-require-confirmation');
            var actionEntryList = root.querySelector('#sd-action-entries');
            var actionValidationLine = root.querySelector('#sd-action-validation');
            var previewMount = root.querySelector('#sd-preview-mount');
            var previewPurchase = root.querySelector('#sd-preview-purchase');
            var previewWarnings = root.querySelector('#sd-preview-warnings');
            var previewTokens = root.querySelector('#sd-preview-tokens');
            var tokenList = root.querySelector('#sd-token-list');
            var tokenSearch = root.querySelector('#sd-token-search');
            var tokenStatus = root.querySelector('#sd-token-status');
            var previewStatus = root.querySelector('#sd-preview-status');
            var designSelect = root.querySelector('#sd-design-select');
            var designNameInput = root.querySelector('#sd-design-name');
            var designSaveButton = root.querySelector('#sd-design-save');
            var designLoadButton = root.querySelector('#sd-design-load');
            var designDeleteButton = root.querySelector('#sd-design-delete');
            var designDirtyMark = root.querySelector('#sd-dirty');
            var designStatus = root.querySelector('#sd-design-status');
            var designEmpty = root.querySelector('#sd-design-empty');
            var currentDesignLabel = root.querySelector('#sd-current-design');
            var contextInspector = root.querySelector('#sd-context-inspector');

            // Region A's roster remains precisely its existing state object.
            var draft = { products: [] };
            // Region B presentation is a separate sibling. The V2 store below
            // owns only its transient normalized editor document.
            draft.presentation = { mode: 'per_product', content: '', embeds: [] };
            draft.action = { kind: 'buttons', entries: [] };
            var catalogProducts = [];
            var categories = [];
            var categoryFilter = '';
            // M4: edit mode (null = create) + per-target stale-response guards.
            var editingCategoryId = null;
            var categoryMutationSeq = Object.create(null);
            var destroyed = false;
            var editorStore = null;
            var rail = null;
            var inspector = null;
            var unsubscribeDocument = null;
            var loadSequence = 0;
            var actionValidationSequence = 0;
            var optionFamilySequence = 0;
            var optionRootId = null;
            var optionFamily = [];
            var previewApi = null;
            var shopPreviewViews = NERO.shopPublisherPreview || null;
            var limits = {};
            var savedDesigns = [];
            var currentDesignId = null;
            var draftSourceName = '';
            var dirty = false;
            var baselineSnapshot = null;
            var editRevision = 0;
            var suppressDirty = false;
            var catalogLoaded = false;
            var designListLoaded = false;
            var designListRequestSequence = 0;
            var saveRequestSequence = 0;
            // A create still in flight has no id yet: a second POST would make
            // a duplicate Design, so no save is sent until it answers.
            var createInFlight = false;
            // Bumped whenever the editor switches to another Design (Load, or a
            // fresh draft). A save reply from an older generation updates the
            // saved list only and never rebinds the editor to its id.
            var draftGeneration = 0;
            // The Design whose DELETE is in flight (its id), or null. While it is set, Delete is
            // disabled, no second DELETE is sent, and Load is disabled for that Design.
            var deleteInFlightId = null;
            // Ids of Designs this page has confirmed deleted. A Save reply that arrives after the
            // delete must not put such a Design back into the list or the editor.
            var deletedDesignIds = {};
            var applyPresentationDocument = null;
            var selectedInspectorContext = null;
            var selectedProductId = null;
            // Index of the Select Menu the last per-menu action touched. It is
            // view state only: which menu a NEW choice joins is decided by that
            // menu's own Add choice control, never by a global target picker.
            var actionMenuTargetIndex = 0;
            // Collapsed/expanded choice rows, keyed by product id. Pure view
            // state: collapsing never deletes or edits a choice.
            var expandedChoices = Object.create(null);
            var emojiInFlight = false;
            // Phase A (Message First): auto-preview + auto-save timers. Both are
            // plain debounce timers cleared on destroy; delays are tunable via
            // #sd-root data attributes (used by the live-UX harness).
            var autosaveStatus = root.querySelector('#sd-autosave-status');
            var autoPreviewTimer = null;
            var autosaveTimer = null;
            var autoPreviewMs = 400;
            var autosaveMs = 1500;
            try {
                var attrPreviewMs = parseInt(root.getAttribute('data-auto-preview-ms'), 10);
                if (isFinite(attrPreviewMs) && attrPreviewMs >= 0) autoPreviewMs = attrPreviewMs;
                var attrAutosaveMs = parseInt(root.getAttribute('data-autosave-ms'), 10);
                if (isFinite(attrAutosaveMs) && attrAutosaveMs >= 0) autosaveMs = attrAutosaveMs;
            } catch (_e) { /* attribute tuning is optional */ }

            try { limits = JSON.parse(root.getAttribute('data-limits') || '{}'); } catch (_e) { limits = {}; }
            if (modeSelect && !modeSelect.value) modeSelect.value = 'per_product';
            updateModeHint();

            var model = NERO.embed && NERO.embed.model;
            var storeModule = NERO.embed && NERO.embed.store;
            var validator = NERO.embed && NERO.embed.validate;
            var views = NERO.embed && NERO.embed.views;
            if (NERO.embed && NERO.embed.preview && previewMount) {
                previewApi = NERO.embed.preview.create(previewMount, {
                    now: function () { return Date.now(); },
                    botIdentity: (typeof window !== 'undefined' && window.__BOT_IDENTITY__) || { name: 'Bot', avatar: null },
                    emptyText: 'Configure a complete Shop design to preview the message.',
                });
            }

            function setStatus(message, isError) {
                if (!statusLine) return;
                statusLine.textContent = message || '';
                statusLine.className = isError ? 'sd-status sd-error' : 'sd-status';
            }

            function setDesignStatus(message, isError) {
                if (!designStatus) return;
                designStatus.textContent = message || '';
                designStatus.className = isError ? 'sd-design-status sd-error' : 'sd-design-status';
            }

            // M2 (D5): the unified Design Check panel state. Five states only —
            // checking / valid / warnings / problems / error — surfaced in ONE
            // place; the detail lines below it carry the specific diagnostics.
            var DESIGN_CHECK_TEXT = {
                checking: 'Checking the design automatically…',
                valid: 'Design is valid.',
                warnings: 'Design is valid — preview warnings need review.',
                problems: 'Problems block preview or publish.',
                error: 'Request failed or the connection is unavailable.',
            };
            function setDesignCheck(state) {
                if (!designCheckStatus) return;
                designCheckStatus.textContent = DESIGN_CHECK_TEXT[state] || '';
                designCheckStatus.className = 'sd-check-line sd-check-' + state;
                designCheckStatus.setAttribute('data-check-state', state);
            }

            function cloneJson(value) {
                return value == null ? value : JSON.parse(JSON.stringify(value));
            }

            function stableStringify(value) {
                if (Array.isArray(value)) return '[' + value.map(stableStringify).join(',') + ']';
                if (value && typeof value === 'object') {
                    return '{' + Object.keys(value).sort().map(function (key) {
                        return JSON.stringify(key) + ':' + stableStringify(value[key]);
                    }).join(',') + '}';
                }
                return JSON.stringify(value);
            }

            function currentDesignConfig() {
                var action = draft.action || { kind: 'buttons', entries: [] };
                var hasMenuLayout = (action.kind === 'product_select' || action.kind === 'option_select') &&
                    Array.isArray(action.menus) && action.menus.length > 0;
                var entries = (Array.isArray(action.entries) ? action.entries : []).map(function (entry) {
                    var saved = {};
                    ['product_id', 'label', 'description', 'emoji', 'style'].forEach(function (key) {
                        if (Object.prototype.hasOwnProperty.call(entry, key)) saved[key] = cloneJson(entry[key]);
                    });
                    if (hasMenuLayout && Object.prototype.hasOwnProperty.call(entry, 'menu_index')) {
                        saved.menu_index = cloneJson(entry.menu_index);
                    }
                    // Inline pricing is opt-in and saved as a real boolean, so
                    // a choice that never enabled it keeps its previous shape.
                    if (entry.price_in_label === true) saved.price_in_label = true;
                    return saved;
                });
                var savedAction = { kind: action.kind || 'buttons', entries: entries };
                if (Object.prototype.hasOwnProperty.call(action, 'require_confirmation')) {
                    savedAction.require_confirmation = action.require_confirmation === true;
                }
                if (hasMenuLayout) {
                    // A menu's own choice source (option_of_id) is persisted with
                    // the menu so an option-based menu can reload with the SAME
                    // products even when it has zero choices. product_select
                    // menus store nothing extra, so existing designs are
                    // byte-compatible and no schema changes.
                    savedAction.menus = action.menus.map(function (menu) {
                        var savedMenu = { placeholder: String(menu && menu.placeholder || '') };
                        var source = menuSourceOf(menu);
                        if (source.type === 'options') savedMenu.option_of_id = source.rootId;
                        return savedMenu;
                    });
                } else if (Object.prototype.hasOwnProperty.call(action, 'placeholder')) {
                    savedAction.placeholder = action.placeholder;
                }
                return {
                    presentation: cloneJson(draft.presentation || { mode: 'per_product', content: '', embeds: [] }),
                    products: Array.isArray(draft.products) ? draft.products.slice() : [],
                    action: savedAction,
                };
            }

            function currentDesignSnapshot() {
                return {
                    name: String(designNameInput && designNameInput.value || '').trim(),
                    source_template_name: draftSourceName || null,
                    design: currentDesignConfig(),
                };
            }

            function hasMeaningfulDraft() {
                var presentation = draft.presentation || {};
                var action = draft.action || {};
                return !!(String(designNameInput && designNameInput.value || '').trim() || draftSourceName ||
                    (draft.products && draft.products.length) ||
                    (presentation.mode && presentation.mode !== 'per_product') || presentation.content ||
                    (presentation.embeds && presentation.embeds.length) ||
                    (action.entries && action.entries.length) || action.placeholder ||
                    action.require_confirmation === true ||
                    (action.menus && action.menus.length));
            }

            function refreshDirtyState() {
                var next = baselineSnapshot !== null
                    ? stableStringify(currentDesignSnapshot()) !== baselineSnapshot
                    : hasMeaningfulDraft();
                if (suppressDirty) return;
                dirty = !!next;
                if (designDirtyMark) {
                    designDirtyMark.hidden = !dirty;
                    designDirtyMark.textContent = dirty ? 'Unsaved changes' : 'All changes saved';
                }
                if (currentDesignLabel) {
                    currentDesignLabel.textContent = currentDesignId == null
                        ? (dirty ? 'New unsaved design' : 'New design')
                        : 'Editing saved design #' + currentDesignId;
                }
                scheduleAutosave();
            }

            // ── Phase A (Message First): live preview + auto-save ────────────
            // Debounced timers drive both features. There is NO manual
            // Validate/Refresh fallback anywhere: environments without a timer
            // API cannot auto-check (test harnesses must provide timers or
            // exercise the scheduler directly); browsers always have timers.
            var hasTimers = typeof setTimeout === 'function' && typeof clearTimeout === 'function';
            function setAutosaveStatus(text, kind) {
                if (!autosaveStatus) return;
                autosaveStatus.textContent = text || '';
                autosaveStatus.className = 'sd-autosave' + (kind ? ' sd-autosave-' + kind : '');
            }

            function scheduleAutoPreview() {
                if (destroyed || !hasTimers) return;
                if (autoPreviewTimer !== null) { clearTimeout(autoPreviewTimer); autoPreviewTimer = null; }
                autoPreviewTimer = setTimeout(function () {
                    autoPreviewTimer = null;
                    if (destroyed || ctx.isDestroyed()) return;
                    // A synchronous throw from a fetch implementation must never
                    // escape a timer and break the page.
                    try { validateActionDraft(); } catch (_e) { /* keep the draft usable */ }
                }, autoPreviewMs);
            }

            function scheduleAutosave() {
                if (destroyed || !hasTimers || suppressDirty || !dirty) return;
                if (autosaveTimer !== null) { clearTimeout(autosaveTimer); autosaveTimer = null; }
                setAutosaveStatus('Unsaved changes — auto-save pending…', 'busy');
                autosaveTimer = setTimeout(function () {
                    autosaveTimer = null;
                    if (destroyed || ctx.isDestroyed() || suppressDirty || !dirty) return;
                    try { performAutosave(); } catch (_e) {
                        setAutosaveStatus('Auto-save failed.', 'error');
                    }
                }, autosaveMs);
            }

            // Deliberate sibling of the Save button handler below: same
            // envelope and the same deleted-design guards, but WITHOUT the
            // editor re-normalization (restoreSavedDesign) — an auto-save
            // persists the exact snapshot the user is looking at, and never
            // re-renders or re-previews underneath them mid-flow. The manual
            // button keeps its exact wording, name check and normalization.
            function performAutosave() {
                if (!hasMeaningfulDraft()) return;
                // Its reply re-checks dirty state and schedules the next save.
                if (createInFlight) return;
                var name = String(designNameInput && designNameInput.value || '').trim();
                if (!name) {
                    name = 'Shop design ' + new Date().toISOString().slice(0, 16).replace('T', ' ');
                    if (designNameInput) designNameInput.value = name;
                }
                setAutosaveStatus('Auto-saving…', 'busy');
                var body = currentDesignSnapshot();
                if (currentDesignId !== null) body.id = currentDesignId;
                var requestSequence = ++saveRequestSequence;
                var generation = draftGeneration;
                var creating = body.id == null;
                if (creating) createInFlight = true;
                requestJSON(DESIGNS_URL, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                }).then(function (data) {
                    if (creating) createInFlight = false;
                    if (destroyed || ctx.isDestroyed() || requestSequence !== saveRequestSequence) return;
                    if (!data || !data.success || !data.design) throw new Error((data && (data.error || data.message)) || 'Design could not be saved.');
                    var record = data.design;
                    if (deletedDesignIds[Number(record.id)] === true) return;
                    record.draft_problems = data.draft_problems || [];
                    upsertSavedDesign(record);
                    // Another Design was loaded meanwhile: list it, leave the editor alone.
                    if (generation !== draftGeneration) return;
                    setDesignSelection(String(record.id));
                    setSavedBaseline(record);
                    refreshDirtyState();
                    if (record.draft_problems.length) {
                        setAutosaveStatus('Auto-saved (draft — not publish-ready)', 'busy');
                    } else {
                        setAutosaveStatus('Auto-saved ✓', 'ok');
                    }
                    setDesignStatus('Design saved.');
                    rememberLastDesign(record.id);
                    updateDesignControls();
                    // The saved design's readiness changed; the Publish panel
                    // re-reads it on this signal (selection is unchanged).
                    announceDesignSaved(record);
                }).catch(function (error) {
                    if (creating) createInFlight = false;
                    if (destroyed || ctx.isDestroyed() || requestSequence !== saveRequestSequence) return;
                    if (body.id != null && deletedDesignIds[Number(body.id)] === true) return;
                    if (generation !== draftGeneration) return;
                    setAutosaveStatus('Auto-save failed: ' + (error && error.message ? error.message : 'unknown error'), 'error');
                });
            }

            // Announce every successful save of the CURRENT design so the
            // Publish panel can re-read server readiness. The same design id can
            // be saved repeatedly, so a selection-change listener alone cannot
            // see this. Purely additive: no save semantics change.
            function announceDesignSaved(record) {
                if (!record || record.id === undefined || record.id === null) return;
                if (destroyed || ctx.isDestroyed()) return;
                var detail = { id: record.id, draft_problems: record.draft_problems || [] };
                try {
                    if (typeof window !== 'undefined' && typeof window.CustomEvent === 'function' &&
                            typeof root.dispatchEvent === 'function') {
                        root.dispatchEvent(new window.CustomEvent('sd:design-saved', {
                            bubbles: true, detail: detail,
                        }));
                        return;
                    }
                } catch (_e) { /* fall through to the plain-object dispatch */ }
                if (typeof root.dispatch === 'function') root.dispatch('sd:design-saved', { detail: detail });
            }

            function setSavedBaseline(record) {
                currentDesignId = record && Number.isInteger(Number(record.id)) ? Number(record.id) : null;
                baselineSnapshot = record ? stableStringify({
                    name: String(record.name || '').trim(),
                    source_template_name: record.source_template_name || null,
                    design: record.design,
                }) : null;
                refreshDirtyState();
            }

            function confirmAction(message) {
                return typeof window.confirm !== 'function' || window.confirm(message);
            }

            function setContextInspector(title, lines) {
                selectedProductId = null;
                applyProductSelection();
                if (!contextInspector) return;
                clear(contextInspector);
                contextInspector.appendChild(make(doc, 'strong', '', title));
                (lines || []).forEach(function (line) {
                    contextInspector.appendChild(make(doc, 'div', 'sd-inspector-meta', line));
                });
            }

            function updateDesignControls() {
                var selected = designSelect && designSelect.value;
                var hasSelected = !!selected && isFinite(parseInt(selected, 10));
                // While a DELETE is pending, no selection, list render, Load, or Save may re-enable
                // Delete, and Load stays off for the Design being deleted.
                var deleting = deleteInFlightId !== null;
                var deletingSelected = deleting && hasSelected && parseInt(selected, 10) === deleteInFlightId;
                if (designLoadButton) designLoadButton.disabled = !hasSelected || !catalogLoaded || !designListLoaded || deletingSelected;
                if (designDeleteButton) designDeleteButton.disabled = deleting || !hasSelected || !designListLoaded;
            }

            // ctx.fetchJSON throws a bare "HTTP <status>" and drops the reply body, but the preview
            // and save routes answer 400/409 with the reason (error / problems[]). Read the envelope
            // so the user sees why. Falls back to ctx.fetchJSON where ctx.fetch is unavailable.
            function requestJSON(url, init) {
                if (typeof ctx.fetch !== 'function') return ctx.fetchJSON(url, init);
                return ctx.fetch(url, init).then(function (res) {
                    return res.json().then(function (data) { return data; }, function () { return null; }).then(function (data) {
                        if (!res.ok) {
                            var first = data && Array.isArray(data.problems) && data.problems[0];
                            var reason = (first && first.message) || (data && (data.error || data.message));
                            var failure = new Error(reason ? String(reason) : 'HTTP ' + res.status);
                            failure.status = res.status; failure.data = data; throw failure;
                        }
                        if (data === null || typeof data !== 'object') throw new Error('The server returned an unreadable response.');
                        return data;
                    });
                });
            }

            function setEmojiStatus(message, isError) {
                if (!emojiStatus) return;
                emojiStatus.textContent = message || '';
                emojiStatus.className = isError ? 'sd-status sd-error' : 'sd-muted';
            }

            function updateEmojiControls() {
                var noRoster = !draft.products.length;
                if (emojiPrepareSelected) emojiPrepareSelected.disabled = emojiInFlight || !isRostered(selectedProductId);
                if (emojiPrepareAll) emojiPrepareAll.disabled = emojiInFlight || noRoster;
                if (emojiReconcile) emojiReconcile.disabled = emojiInFlight || noRoster;
                if (emojiRetryUncertain) emojiRetryUncertain.disabled = emojiInFlight;
            }

            function finishEmojiOperation() {
                emojiInFlight = false;
                updateEmojiControls();
            }

            function renderEmojiResults(results) {
                if (!emojiResults) return;
                clear(emojiResults);
                (results || []).forEach(function (result) {
                    var product = productById(Number(result.product_id));
                    var row = make(doc, 'div', 'sd-preview-detail');
                    var label = product ? (product.name || ('Product #' + result.product_id)) : ('Product #' + result.product_id);
                    row.appendChild(make(doc, 'div', 'sd-product-name', label + ': ' + (result.status || result.code || 'unknown')));
                    if (result.message || result.code) row.appendChild(make(doc, 'div', 'sd-muted', result.message || result.code));
                    if (result.emoji_id) row.appendChild(make(doc, 'div', 'sd-product-id', 'Bound emoji ID ' + result.emoji_id));
                    var duplicates = Array.isArray(result.duplicates) ? result.duplicates : [];
                    if (duplicates.length) {
                        row.appendChild(make(doc, 'div', 'sd-muted',
                            'Deterministic-name IDs: ' + duplicates.join(', ') + '. No ID was selected or deleted automatically.'));
                        duplicates.forEach(function (emojiId) {
                            if (result.emoji_id && String(result.emoji_id) === String(emojiId)) return;
                            var remove = make(doc, 'button', 'btn btn-secondary sd-roster-button', 'Delete duplicate ' + emojiId);
                            remove.type = 'button';
                            remove.setAttribute('data-duplicate-id', emojiId);
                            remove.addEventListener('click', function () { deleteEmojiDuplicate(result, String(emojiId)); });
                            row.appendChild(remove);
                        });
                    }
                    emojiResults.appendChild(row);
                });
            }

            function applyEmojiResults(results) {
                var changed = false;
                (results || []).forEach(function (result) {
                    var product = productById(Number(result.product_id));
                    if (!product) return;
                    if (result.status === 'ready' && result.emoji) {
                        product.app_emoji = result.emoji;
                        changed = true;
                    } else if (result.content_hash || result.status === 'unprepared') {
                        product.app_emoji = '';
                        changed = true;
                    }
                });
                renderEmojiResults(results);
                if (changed) {
                    renderCatalog();
                    invalidatePreview('Prepared emoji data changed — refreshing the preview automatically.');
                }
            }

            function runEmojiOperation(operation, productIds) {
                if (emojiInFlight || !Array.isArray(productIds) || !productIds.length) return Promise.resolve(null);
                var preparing = operation === 'prepare';
                var retry = preparing && !!(emojiRetryUncertain && emojiRetryUncertain.checked);
                if (retry && !confirmAction('Retry uncertain emoji creation only after its server quarantine? Discord creation is not exactly-once; a duplicate remains possible.')) {
                    return Promise.resolve(null);
                }
                emojiInFlight = true;
                updateEmojiControls();
                setEmojiStatus(preparing ? 'Preparing stored product icons…' : 'Reconciling with a read-only Discord list…');
                var body = { product_ids: productIds.slice() };
                if (preparing) {
                    body.retry_uncertain = retry;
                    body.acknowledge_duplicate_risk = retry;
                }
                return requestJSON(preparing ? EMOJI_PREPARE_URL : EMOJI_RECONCILE_URL, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
                }).then(function (data) {
                    if (!data || data.success !== true) throw new Error(data && data.error ? data.error : 'Emoji operation failed.');
                    if (destroyed || ctx.isDestroyed()) return null;
                    var results = data && Array.isArray(data.results) ? data.results : [];
                    applyEmojiResults(results);
                    var uncertain = results.some(function (result) { return result.status === 'uncertain' || result.status === 'preparing'; });
                    setEmojiStatus(uncertain
                        ? 'Recovery required: reconcile first. No automatic second create was attempted.'
                        : (preparing ? 'Preparation finished; review each product result.' : 'Read-only reconciliation finished.'));
                    return data;
                }).then(function (data) { finishEmojiOperation(); return data; }, function (error) {
                    finishEmojiOperation();
                    if (!destroyed && !ctx.isDestroyed()) setEmojiStatus(error && error.message ? error.message : 'Emoji operation failed.', true);
                    return null;
                });
            }

            function deleteEmojiDuplicate(result, emojiId) {
                if (emojiInFlight || !result.content_hash || !emojiId) return;
                if (typeof window.prompt !== 'function') return;
                var confirmation = window.prompt('Delete only freshly confirmed duplicate emoji ' + emojiId + '? Type DELETE ' + emojiId + ' to continue.');
                if (confirmation !== 'DELETE ' + emojiId) {
                    setEmojiStatus('Duplicate deletion cancelled; the exact confirmation did not match.');
                    return;
                }
                emojiInFlight = true;
                updateEmojiControls();
                setEmojiStatus('Freshly confirming and deleting only duplicate ' + emojiId + '…');
                requestJSON(EMOJI_DELETE_URL, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ content_hash: result.content_hash, emoji_id: emojiId,
                        confirmation: 'DELETE ' + emojiId }),
                }).then(function (data) {
                    finishEmojiOperation();
                    if (destroyed || ctx.isDestroyed()) return;
                    if (!data || data.success !== true) {
                        setEmojiStatus(data && data.error ? data.error : 'Duplicate deletion was not confirmed.', true);
                        return;
                    }
                    setEmojiStatus('Deleted confirmed duplicate ' + emojiId + '. Reconciling the remaining ID…');
                    runEmojiOperation('reconcile', [Number(result.product_id)]);
                }, function (error) {
                    finishEmojiOperation();
                    if (!destroyed && !ctx.isDestroyed()) setEmojiStatus(error && error.message ? error.message : 'Duplicate deletion failed.', true);
                });
            }

            if (emojiPrepareSelected) ctx.on(emojiPrepareSelected, 'click', function () {
                if (isRostered(selectedProductId)) runEmojiOperation('prepare', [selectedProductId]);
            });
            if (emojiPrepareAll) ctx.on(emojiPrepareAll, 'click', function () {
                runEmojiOperation('prepare', draft.products.slice());
            });
            if (emojiReconcile) ctx.on(emojiReconcile, 'click', function () {
                runEmojiOperation('reconcile', draft.products.slice());
            });

            // Setting select.value in code fires no event, so dependents (the Publications panel)
            // would keep showing the previous Design's records. Announce a real selection change,
            // and only a real one: a list refresh that keeps the same Design must not reload anything.
            function setDesignSelection(next, previous) {
                if (!designSelect) return;
                var before = previous === undefined ? designSelect.value : previous;
                designSelect.value = next;
                if (next) rememberLastDesign(next);
                if (String(designSelect.value) === String(before)) return;
                if (typeof designSelect.dispatchEvent === 'function' && typeof window.Event === 'function') {
                    designSelect.dispatchEvent(new window.Event('change', { bubbles: true }));
                } else if (typeof designSelect.dispatch === 'function') {
                    designSelect.dispatch('change');
                }
            }

            // Remembering which saved design you were last editing makes coming
            // back cheap: the list preselects it. It never loads, creates, or
            // overwrites anything by itself — Load stays an explicit action, so
            // a half-finished draft cannot be replaced behind your back.
            var LAST_DESIGN_KEY = 'nero.shopDesigner.lastDesignId';
            var designListLoadAnnounced = false;
            function rememberLastDesign(id) {
                try {
                    var store = window && window.localStorage;
                    if (!store) return;
                    if (id === null || id === undefined || id === '') store.removeItem(LAST_DESIGN_KEY);
                    else store.setItem(LAST_DESIGN_KEY, String(id));
                } catch (_e) { /* private mode / disabled storage: not important */ }
            }
            function lastDesignId() {
                try {
                    var store = window && window.localStorage;
                    var value = store ? store.getItem(LAST_DESIGN_KEY) : null;
                    return value === null || value === undefined || value === '' ? null : String(value);
                } catch (_e) { return null; }
            }

            function renderSavedDesigns() {
                if (!designSelect) return;
                var selected = designSelect.value;
                // The selection the DOM actually showed before this rebuild.
                // The remembered preselect below can promote `selected` while
                // the select is still empty (first load, or a list reload that
                // cleared it), and setDesignSelection must announce THAT
                // transition as a real change: comparing against the promoted
                // id would mask it, so dependents (the Publication panel) would
                // never learn a Design is selected and its Publish gate would
                // stay closed with "Waiting for this design's publication
                // list to load." forever. A rebuild that keeps the same Design
                // still compares equal and reloads nothing.
                var previousSelection = selected;
                if (!selected) {
                    var remembered = lastDesignId();
                    if (remembered && (savedDesigns || []).some(function (record) {
                        return String(record.id) === remembered;
                    })) selected = remembered;
                }
                clear(designSelect);
                var prompt = make(doc, 'option', '', savedDesigns.length ? 'Select a saved design…' : 'No saved designs');
                prompt.value = '';
                designSelect.appendChild(prompt);
                (savedDesigns || []).forEach(function (record) {
                    var option = make(doc, 'option', '', record.name || ('Design #' + record.id));
                    option.value = String(record.id);
                    // Derived publish-readiness (DRAFT SAVE contract) travels on
                    // the option so the Publish checklist can explain the gate.
                    option.draftProblems = JSON.stringify(record.draft_problems || []);
                    designSelect.appendChild(option);
                });
                var found = savedDesigns.some(function (record) { return String(record.id) === selected; });
                setDesignSelection(found ? selected : '', previousSelection);
                if (found && selected && !designListLoadAnnounced) {
                    // Say what was preselected, so the selection is never a
                    // mystery and nobody assumes it is already open.
                    designListLoadAnnounced = true;
                    setDesignStatus('Last edited design selected — press Load to reopen it. Nothing has been changed.');
                }
                if (designEmpty) {
                    designEmpty.hidden = savedDesigns.length > 0;
                    designEmpty.textContent = savedDesigns.length
                        ? '' : 'No saved designs yet. Configure a design and choose Save design.';
                }
                updateDesignControls();
            }

            function upsertSavedDesign(record) {
                // Invalidate a possibly in-flight initial list response so it
                // cannot overwrite a just-completed Save with stale rows.
                designListRequestSequence += 1;
                designListLoaded = true;
                if (designSelect) designSelect.disabled = false;
                var found = false;
                savedDesigns = (savedDesigns || []).map(function (existing) {
                    if (Number(existing.id) !== Number(record.id)) return existing;
                    found = true;
                    return record;
                });
                if (!found) savedDesigns.push(record);
                savedDesigns.sort(function (a, b) {
                    var byName = String(a.name || '').localeCompare(String(b.name || ''));
                    return byName || Number(a.id) - Number(b.id);
                });
                renderSavedDesigns();
            }

            function loadSavedDesignList() {
                var requestId = ++designListRequestSequence;
                designListLoaded = false;
                if (designSelect) {
                    designSelect.disabled = true;
                    clear(designSelect);
                    var loading = make(doc, 'option', '', 'Loading saved designs…');
                    loading.value = '';
                    designSelect.appendChild(loading);
                }
                if (designEmpty) designEmpty.hidden = true;
                setDesignStatus('Loading saved designs…');
                updateDesignControls();
                ctx.fetchJSON(DESIGNS_URL).then(function (data) {
                    if (destroyed || ctx.isDestroyed() || requestId !== designListRequestSequence) return;
                    if (!data || !Array.isArray(data.designs)) throw new Error((data && data.error) || 'Saved designs could not be loaded.');
                    savedDesigns = data.designs;
                    designListLoaded = true;
                    if (designSelect) designSelect.disabled = false;
                    renderSavedDesigns();
                    // renderSavedDesigns() explains a preselected design; do not
                    // overwrite that with a bare count.
                    if (!designSelect || !designSelect.value) {
                        setDesignStatus(savedDesigns.length ? savedDesigns.length + ' saved design(s) available.' : 'No saved designs yet.');
                    }
                }).catch(function (error) {
                    if (destroyed || ctx.isDestroyed() || requestId !== designListRequestSequence) return;
                    savedDesigns = [];
                    designListLoaded = false;
                    if (designSelect) designSelect.disabled = true;
                    renderSavedDesigns();
                    if (designEmpty) {
                        designEmpty.hidden = false;
                        designEmpty.textContent = 'Saved designs could not be loaded. Retry by refreshing this page.';
                    }
                    setDesignStatus(error && error.message ? error.message : 'Saved designs could not be loaded.', true);
                });
            }

            function clearPreviewOutput() {
                if (previewApi) previewApi.updatePayload({ content: '', embeds: [] });
                if (shopPreviewViews && previewPurchase) shopPreviewViews.renderPurchase(doc, previewPurchase, null);
                if (previewWarnings) {
                    clear(previewWarnings);
                    previewWarnings.appendChild(make(doc, 'div', 'sp-muted', 'No preview yet.'));
                }
                if (previewTokens) {
                    clear(previewTokens);
                    previewTokens.appendChild(make(doc, 'div', 'sp-muted', 'No resolution yet.'));
                }
            }

            function invalidatePreview(message) {
                actionValidationSequence += 1;
                // The resolved labels belong to the preview being cleared; a
                // stale one must never be shown against an edited choice.
                lastResolvedLabels = null;
                clearPreviewOutput();
                setDesignCheck('checking');
                if (previewStatus) previewStatus.textContent = message || 'Draft changed — rechecking the design automatically.';
                if (!suppressDirty) {
                    editRevision += 1;
                    refreshDirtyState();
                }
                // Phase A: the preview is live — a settled edit rebuilds it
                // automatically through the same validate/preview pipeline.
                scheduleAutoPreview();
            }

            function renderCompletePreview(preview) {
                if (previewApi) {
                    previewApi.updatePayload({
                        content: preview.content || '',
                        embeds: preview.embeds || [],
                    });
                }
                if (shopPreviewViews) {
                    shopPreviewViews.renderPurchase(doc, previewPurchase, preview.action);
                    shopPreviewViews.renderWarnings(doc, previewWarnings, preview.warnings || []);
                    shopPreviewViews.renderTokens(doc, previewTokens, preview.tokens || {});
                }
            }

            function productById(id) {
                for (var i = 0; i < catalogProducts.length; i += 1) if (catalogProducts[i].id === id) return catalogProducts[i];
                return null;
            }
            function isRootProduct(product) {
                return !!product && (product.option_of_id === null || product.option_of_id === undefined);
            }
            // Display-only: mirrors the product shown in the context inspector onto
            // the catalog/roster rows. It never touches draft, preview or dirty state.
            function applyProductSelection() {
                [[available, 'data-available-id'], [rosterList, 'data-roster-id']].forEach(function (pair) {
                    var list = pair[0];
                    if (!list || !list.children) return;
                    for (var i = 0; i < list.children.length; i += 1) {
                        var row = list.children[i];
                        if (!row || !row.getAttribute) continue;
                        var raw = row.getAttribute(pair[1]);
                        if (raw === null || raw === undefined) continue;
                        var on = selectedProductId !== null && parseInt(raw, 10) === selectedProductId;
                        if (row.classList) { if (on) row.classList.add('sd-selected'); else row.classList.remove('sd-selected'); }
                        if (on) row.setAttribute('aria-current', 'true');
                        else if (row.removeAttribute) row.removeAttribute('aria-current');
                    }
                });
                updateEmojiControls();
            }
            function rowIdFromTarget(target, container, attr) {
                var node = target;
                while (node && node !== container) {
                    if (node.getAttribute) {
                        var raw = node.getAttribute(attr);
                        if (raw !== null && raw !== undefined) { var id = parseInt(raw, 10); return isFinite(id) ? id : null; }
                    }
                    node = node.parentNode;
                }
                return null;
            }
            function activeElement() {
                return doc.activeElement || doc.__focused || null;
            }
            function captureViewState(anchor) {
                var elements = [];
                function remember(element) {
                    if (!element || elements.some(function (item) { return item.element === element; })) return;
                    var top = element.scrollTop;
                    var left = element.scrollLeft;
                    if (typeof top === 'number' || typeof left === 'number') {
                        elements.push({ element: element, top: top, left: left });
                    }
                }
                var node = anchor;
                while (node && node !== doc) {
                    remember(node);
                    node = node.parentNode;
                }
                remember(doc.body);
                remember(doc.documentElement);
                var view = doc.defaultView || (typeof window !== 'undefined' ? window : null);
                return {
                    anchor: anchor,
                    elements: elements,
                    view: view,
                    x: view && typeof view.pageXOffset === 'number' ? view.pageXOffset : 0,
                    y: view && typeof view.pageYOffset === 'number' ? view.pageYOffset : 0,
                };
            }
            function restoreViewState(state, focusTarget) {
                if (!state) return;
                if (focusTarget && !focusTarget.disabled && doc.contains(focusTarget) && typeof focusTarget.focus === 'function') {
                    try { focusTarget.focus({ preventScroll: true }); }
                    catch (_focusError) { focusTarget.focus(); }
                }
                function restoreScroll() {
                    if (state.anchor && !doc.contains(state.anchor)) return;
                    state.elements.forEach(function (item) {
                        if (!doc.contains(item.element)) return;
                        if (typeof item.top === 'number') item.element.scrollTop = item.top;
                        if (typeof item.left === 'number') item.element.scrollLeft = item.left;
                    });
                    if (state.view && typeof state.view.scrollTo === 'function') {
                        try { state.view.scrollTo(state.x, state.y); } catch (_scrollError) { }
                    }
                }
                restoreScroll();
                if (state.view && typeof state.view.requestAnimationFrame === 'function') {
                    state.view.requestAnimationFrame(restoreScroll);
                }
            }
            function moveListChild(container, child, targetIndex) {
                if (!container || !child || child.parentNode !== container) return;
                var children = container.children;
                var from = -1;
                for (var i = 0; i < children.length; i += 1) {
                    if (children[i] === child) { from = i; break; }
                }
                if (from < 0 || from === targetIndex) return;
                var reference = from < targetIndex
                    ? (children[targetIndex + 1] || null)
                    : (children[targetIndex] || null);
                container.insertBefore(child, reference);
            }
            function preferredRowControl(row, attribute, operation) {
                if (!row) return null;
                var candidate = row.querySelector('[' + attribute + '="' + operation + '"]');
                if (candidate && !candidate.disabled) return candidate;
                var alternate = operation === 'up' ? 'down' : (operation === 'down' ? 'up' : 'remove');
                candidate = row.querySelector('[' + attribute + '="' + alternate + '"]');
                if (candidate && !candidate.disabled) return candidate;
                var buttons = row.querySelectorAll('button');
                for (var i = 0; i < buttons.length; i += 1) {
                    if (!buttons[i].disabled) return buttons[i];
                }
                return null;
            }
            function showProductContext(id) {
                var product = productById(id);
                selectedInspectorContext = { type: 'product', id: id };
                var details = ['Product ID: ' + id];
                if (product) {
                    details.push('Type: ' + (product.type || 'other'));
                    details.push(product.option_of_id == null ? 'Root product' : 'Direct option of product ID ' + product.option_of_id);
                    details.push(product.enabled === 0 || product.enabled === false ? 'Disabled in catalog' : 'Enabled in catalog');
                } else details.push('Product is not present in the current live catalog.');
                setContextInspector(product ? (product.name || ('Product #' + id)) : ('Product #' + id), details);
                selectedProductId = id;
                applyProductSelection();
            }
            function showActionContext(index) {
                var entry = draft.action.entries[index];
                if (!entry) return;
                selectedInspectorContext = { type: 'action', index: index, id: entry.product_id };
                var lines = ['Action kind: ' + actionKindDisplay(draft.action.kind), 'Product ID: ' + entry.product_id];
                if (draft.action.kind === 'option_select') lines.push('Root product ID: ' + (optionRootId == null ? 'not selected' : optionRootId));
                if (hasMenuLayout()) lines.push('Select Menu: ' + (actionMenuIndex(entry) + 1));
                lines.push('Entry position: ' + (index + 1));
                setContextInspector('Purchase action entry', lines);
            }
            function categoryById(id) {
                for (var i = 0; i < categories.length; i += 1) if (categories[i].id === id) return categories[i];
                return null;
            }
            function isRostered(id) { return draft.products.indexOf(id) !== -1; }
            function productCategoryKey(product) {
                if (product.category_id === null || product.category_id === undefined) return 'none';
                return categoryById(product.category_id) ? String(product.category_id) : 'none';
            }

            function renderCategoryFilter() {
                var prior = categoryFilter;
                clear(categorySelect);
                var all = make(doc, 'option', '', 'All categories'); all.value = ''; categorySelect.appendChild(all);
                var counts = {}; var uncategorized = 0;
                catalogProducts.forEach(function (product) {
                    if (!isRootProduct(product)) return;
                    var key = productCategoryKey(product);
                    if (key === 'none') uncategorized += 1; else counts[key] = (counts[key] || 0) + 1;
                });
                categories.forEach(function (category) {
                    var key = String(category.id); var option = make(doc, 'option', '', categoryName(category) + ' (' + (counts[key] || 0) + ')');
                    option.value = key; categorySelect.appendChild(option);
                });
                var none = make(doc, 'option', '', 'No category (' + uncategorized + ')'); none.value = 'none'; categorySelect.appendChild(none);
                var exists = prior === '' || prior === 'none' || categories.some(function (category) { return String(category.id) === prior; });
                categoryFilter = exists ? prior : ''; categorySelect.value = categoryFilter;
            }

            // ── M4: category management (existing API only; compact UI) ──
            function beginCategoryMutation(key) {
                var seq = (categoryMutationSeq[key] || 0) + 1;
                categoryMutationSeq[key] = seq;
                return seq;
            }
            function isCurrentCategoryMutation(key, seq) {
                return categoryMutationSeq[key] === seq;
            }
            function setCategoryStatus(message, isError) {
                if (!categoryStatusEl) return;
                categoryStatusEl.textContent = message || '';
                categoryStatusEl.className = isError ? 'sd-status sd-error' : 'sd-muted';
            }
            function categoryFormValues() {
                return {
                    name: String(categoryNameInput && categoryNameInput.value || '').trim(),
                    emoji: String(categoryEmojiInput && categoryEmojiInput.value || '').trim(),
                    enabled: categoryEnabledInput && categoryEnabledInput.checked ? 1 : 0,
                };
            }
            function fillCategoryForm(category) {
                if (categoryNameInput) categoryNameInput.value = category ? (category.name || '') : '';
                if (categoryEmojiInput) categoryEmojiInput.value = category ? (category.emoji || '') : '';
                if (categoryEnabledInput) categoryEnabledInput.checked = !category || String(category.enabled) !== '0';
            }
            function resetCategoryForm() {
                editingCategoryId = null;
                fillCategoryForm(null);
                if (categorySaveButton) categorySaveButton.textContent = 'Create category';
                if (categoryCancelButton) categoryCancelButton.hidden = true;
                renderCategoryManager();
            }
            function renderCategoryManager() {
                if (!categoryList) return;
                clear(categoryList);
                if (!categories.length) {
                    categoryList.appendChild(make(doc, 'li', 'sd-empty', 'No categories yet.'));
                    return;
                }
                categories.forEach(function (category) {
                    var item = make(doc, 'li', 'sd-category-item');
                    item.setAttribute('data-category-id', category.id);
                    item.appendChild(make(doc, 'span', 'sd-category-name', categoryName(category)));
                    item.appendChild(make(doc, 'span', 'sd-category-count', String(category.product_count || 0) + ' product(s)'));
                    if (editingCategoryId !== null && String(editingCategoryId) === String(category.id)) {
                        item.appendChild(make(doc, 'span', 'sd-category-editing', 'editing'));
                    }
                    var rowActions = make(doc, 'div', 'sd-category-actions');
                    var edit = make(doc, 'button', 'btn btn-secondary', 'Edit');
                    edit.type = 'button'; edit.setAttribute('data-category-edit', category.id);
                    if (editingCategoryId !== null && String(editingCategoryId) === String(category.id)) edit.disabled = true;
                    var remove = make(doc, 'button', 'btn btn-secondary', 'Delete');
                    remove.type = 'button'; remove.setAttribute('data-category-delete', category.id);
                    rowActions.appendChild(edit); rowActions.appendChild(remove);
                    item.appendChild(rowActions);
                    categoryList.appendChild(item);
                });
            }
            function saveCategory() {
                if (!categoryNameInput) return;
                var values = categoryFormValues();
                if (!values.name) {
                    setCategoryStatus('Category name must be a non-empty string.', true);
                    return;
                }
                var editing = editingCategoryId !== null;
                var key = editing ? 'cat:' + editingCategoryId : 'cat:new';
                var seq = beginCategoryMutation(key);
                var body = { name: values.name, emoji: values.emoji, enabled: values.enabled };
                if (editing) body.id = editingCategoryId;
                if (categorySaveButton) categorySaveButton.disabled = true;
                setCategoryStatus(editing ? 'Saving category…' : 'Creating category…', false);
                requestJSON(CATEGORIES_URL, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                }).then(function (data) {
                    if (destroyed || ctx.isDestroyed() || !isCurrentCategoryMutation(key, seq)) return;
                    var category = data && data.category;
                    if (!data || !data.success || !category) {
                        throw new Error((data && (data.error || data.message)) || 'Category could not be saved.');
                    }
                    if (editing) {
                        for (var i = 0; i < categories.length; i += 1) {
                            if (String(categories[i].id) === String(category.id)) {
                                category.product_count = categories[i].product_count;
                                categories[i] = category;
                                break;
                            }
                        }
                        setCategoryStatus('Category updated.', false);
                    } else {
                        category.product_count = 0;
                        categories.push(category);
                        setCategoryStatus('Category created.', false);
                    }
                    resetCategoryForm();
                    renderCategoryFilter(); renderCategoryManager(); renderAvailable();
                }).catch(function (error) {
                    if (destroyed || ctx.isDestroyed() || !isCurrentCategoryMutation(key, seq)) return;
                    setCategoryStatus((error && error.message) || 'Request failed. Nothing was changed.', true);
                }).then(function () {
                    if (isCurrentCategoryMutation(key, seq) && categorySaveButton) categorySaveButton.disabled = false;
                });
            }
            function deleteCategory(id) {
                var category = categoryById(id);
                if (!category) return;
                var proceed = window.confirm(
                    'Delete the category "' + categoryName(category) + '"?\n\n' +
                    'Products assigned to it will become "No category" (unassigned). ' +
                    'Nothing else about those products changes. This cannot be undone.');
                if (!proceed) return;
                var key = 'cat:' + id;
                var seq = beginCategoryMutation(key);
                setCategoryStatus('Deleting category…', false);
                requestJSON(CATEGORIES_URL + '/' + encodeURIComponent(id), {
                    method: 'DELETE',
                    headers: { 'Content-Type': 'application/json' },
                }).then(function (data) {
                    if (destroyed || ctx.isDestroyed() || !isCurrentCategoryMutation(key, seq)) return;
                    if (!data || !data.success) {
                        throw new Error((data && (data.error || data.message)) || 'Category could not be deleted.');
                    }
                    categories = categories.filter(function (entry) { return String(entry.id) !== String(id); });
                    // The server NULLs the links; mirror that locally at once.
                    catalogProducts.forEach(function (product) {
                        if (product.category_id !== null && product.category_id !== undefined &&
                                String(product.category_id) === String(id)) product.category_id = null;
                    });
                    if (editingCategoryId !== null && String(editingCategoryId) === String(id)) {
                        editingCategoryId = null;
                        fillCategoryForm(null);
                        if (categorySaveButton) categorySaveButton.textContent = 'Create category';
                        if (categoryCancelButton) categoryCancelButton.hidden = true;
                    }
                    setCategoryStatus('Category deleted. Its products are now "No category".', false);
                    renderCategoryFilter(); renderCategoryManager(); renderAvailable();
                }).catch(function (error) {
                    if (destroyed || ctx.isDestroyed() || !isCurrentCategoryMutation(key, seq)) return;
                    setCategoryStatus((error && error.message) || 'Request failed. The category was not deleted.', true);
                });
            }
            function assignProductCategory(productId, categoryId) {
                var product = productById(productId);
                if (!product) return;
                var key = 'prod:' + productId;
                var seq = beginCategoryMutation(key);
                var previous = (product.category_id === undefined) ? null : product.category_id;
                setCategoryStatus('Updating product category…', false);
                requestJSON('/api/shop-publisher/products/category', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ product_id: productId, category_id: categoryId }),
                }).then(function (data) {
                    if (destroyed || ctx.isDestroyed() || !isCurrentCategoryMutation(key, seq)) return;
                    if (!data || !data.success) {
                        throw new Error((data && (data.error || data.message)) || 'Category could not be assigned.');
                    }
                    product.category_id = categoryId;
                    if (previous !== null && previous !== undefined) {
                        var oldCategory = categoryById(previous);
                        if (oldCategory && oldCategory.product_count) oldCategory.product_count -= 1;
                    }
                    if (categoryId !== null) {
                        var newCategory = categoryById(categoryId);
                        if (newCategory) newCategory.product_count = (newCategory.product_count || 0) + 1;
                    }
                    setCategoryStatus('Product category updated.', false);
                    renderCategoryFilter(); renderCategoryManager(); renderAvailable();
                }).catch(function (error) {
                    if (destroyed || ctx.isDestroyed() || !isCurrentCategoryMutation(key, seq)) return;
                    setCategoryStatus((error && error.message) || 'Request failed. The category was not changed.', true);
                    renderAvailable(); // the row's select falls back to the stored value
                });
            }
            function editCategory(id) {
                var category = categoryById(id);
                if (!category) return;
                editingCategoryId = id;
                fillCategoryForm(category);
                if (categorySaveButton) categorySaveButton.textContent = 'Save changes';
                if (categoryCancelButton) categoryCancelButton.hidden = false;
                renderCategoryManager();
                setCategoryStatus('Editing "' + categoryName(category) + '".', false);
            }

            function renderAvailable() {
                clear(available);
                var visible = catalogProducts.filter(function (product) {
                    return isRootProduct(product) && (!categoryFilter || productCategoryKey(product) === categoryFilter);
                });
                if (!visible.length) { available.appendChild(make(doc, 'li', 'sd-empty', 'No root products in this category.')); return; }
                visible.forEach(function (product) {
                    var item = make(doc, 'li', 'sd-product'); item.setAttribute('data-available-id', product.id); var main = make(doc, 'div', 'sd-product-main');
                    var identity = make(doc, 'div', 'sd-product-identity');
                    identity.appendChild(make(doc, 'div', 'sd-product-name', product.name || ('#' + product.id)));
                    identity.appendChild(make(doc, 'div', 'sd-product-id', 'Product ID ' + product.id));
                    var metadata = make(doc, 'div', 'sd-product-meta');
                    formatProductMeta(product).forEach(function (field) { metadata.appendChild(make(doc, 'span', 'sd-product-meta-item', field)); });
                    var key = productCategoryKey(product); var category = key === 'none' ? null : categoryById(product.category_id);
                    metadata.appendChild(make(doc, 'span', 'sd-category', category ? 'Category: ' + categoryName(category) : 'No category'));
                    identity.appendChild(metadata); main.appendChild(identity);
                    var actions = make(doc, 'div', 'sd-product-actions');
                    // M4: assign/unassign this product's category in place.
                    var productCategory = make(doc, 'select', 'form-input sd-product-category');
                    productCategory.setAttribute('data-product-category', product.id);
                    productCategory.setAttribute('aria-label', 'Category for ' + (product.name || ('product ' + product.id)));
                    var noCategory = make(doc, 'option', '', 'No category'); noCategory.value = '';
                    productCategory.appendChild(noCategory);
                    categories.forEach(function (category) {
                        var option = make(doc, 'option', '', categoryName(category));
                        option.value = String(category.id);
                        productCategory.appendChild(option);
                    });
                    productCategory.value = (product.category_id === null || product.category_id === undefined)
                        ? '' : String(product.category_id);
                    actions.appendChild(productCategory);
                    var add = make(doc, 'button', 'btn btn-secondary', isRostered(product.id) ? 'Added' : 'Add');
                    add.type = 'button'; add.disabled = isRostered(product.id); add.setAttribute('data-add-product', product.id);
                    add.setAttribute('aria-label', (isRostered(product.id) ? 'Already added ' : 'Add ') + (product.name || ('product ' + product.id)));
                    actions.appendChild(add); main.appendChild(actions); item.appendChild(main); available.appendChild(item);
                });
                applyProductSelection();
            }

            function renderRoster() {
                clear(rosterList); rosterEmpty.hidden = draft.products.length > 0;
                rosterCount.textContent = draft.products.length + (draft.products.length === 1 ? ' product' : ' products');
                // M3 workflow: offer the next step once products exist, but never
                // force navigation — the button simply appears and stays optional.
                if (continuePresentation) continuePresentation.hidden = draft.products.length === 0;
                draft.products.forEach(function (id, index) {
                    var product = productById(id); var item = make(doc, 'li', 'sd-roster-item'); item.setAttribute('data-roster-id', id);
                    var main = make(doc, 'div', 'sd-roster-main'); main.appendChild(make(doc, 'span', 'sd-roster-index', String(index + 1) + '.'));
                    var identity = make(doc, 'div', 'sd-roster-name'); identity.appendChild(make(doc, 'div', 'sd-product-name', product ? (product.name || ('#' + id)) : ('Product #' + id)));
                    identity.appendChild(make(doc, 'div', 'sd-product-id', 'Root product ID ' + id));
                    if (product) identity.appendChild(make(doc, 'div', 'sd-muted',
                        product.app_emoji ? 'Product image emoji prepared' : 'Product image emoji not prepared'));
                    if (product) { var meta = make(doc, 'div', 'sd-product-meta'); formatProductMeta(product).forEach(function (field) { meta.appendChild(make(doc, 'span', 'sd-product-meta-item', field)); }); identity.appendChild(meta); }
                    main.appendChild(identity); var actions = make(doc, 'div', 'sd-roster-actions');
                    [{ action: 'up', label: '↑', title: 'Move up', disabled: index === 0 }, { action: 'down', label: '↓', title: 'Move down', disabled: index === draft.products.length - 1 }, { action: 'remove', label: 'Remove', title: 'Remove from roster', disabled: false }].forEach(function (control) {
                        var button = make(doc, 'button', 'btn btn-secondary sd-roster-button', control.label); button.type = 'button'; button.disabled = control.disabled;
                        button.title = control.title; button.setAttribute('data-roster-action', control.action); button.setAttribute('data-product-id', id); actions.appendChild(button);
                    });
                    main.appendChild(actions); item.appendChild(main); rosterList.appendChild(item);
                });
                applyProductSelection();
            }
            function refreshRosterOrderDom() {
                rosterEmpty.hidden = draft.products.length > 0;
                rosterCount.textContent = draft.products.length + (draft.products.length === 1 ? ' product' : ' products');
                draft.products.forEach(function (id, index) {
                    var row = null;
                    for (var childIndex = 0; childIndex < rosterList.children.length; childIndex += 1) {
                        if (Number(rosterList.children[childIndex].getAttribute('data-roster-id')) === Number(id)) {
                            row = rosterList.children[childIndex];
                            break;
                        }
                    }
                    if (!row) return;
                    moveListChild(rosterList, row, index);
                    row.setAttribute('data-roster-id', id);
                    var position = row.querySelector('.sd-roster-index');
                    if (position) position.textContent = String(index + 1) + '.';
                    var controls = row.querySelectorAll('[data-roster-action]');
                    for (var controlIndex = 0; controlIndex < controls.length; controlIndex += 1) {
                        var control = controls[controlIndex];
                        var operation = control.getAttribute('data-roster-action');
                        control.setAttribute('data-product-id', id);
                        control.disabled = operation === 'up' ? index === 0
                            : (operation === 'down' ? index === draft.products.length - 1 : false);
                    }
                });
                applyProductSelection();
            }
            function renderCatalog() { renderAvailable(); renderRoster(); renderActionEntries(); }

            // Adding a catalog item must not replace the list that contains the
            // clicked button: detaching the focused node makes browsers drop
            // focus and can reset the page scroll when the list is tall. Update
            // only that row's button, then render the changed roster/action.
            function markAvailableProductAdded(id, button) {
                if (!button || !available) return;
                if (doc.activeElement === button) {
                    var buttons = available.querySelectorAll('[data-add-product]');
                    var currentIndex = -1;
                    for (var i = 0; i < buttons.length; i += 1) {
                        if (buttons[i] === button) { currentIndex = i; break; }
                    }
                    var next = null;
                    for (var after = currentIndex + 1; after < buttons.length; after += 1) {
                        if (!buttons[after].disabled) { next = buttons[after]; break; }
                    }
                    if (!next) {
                        for (var before = currentIndex - 1; before >= 0; before -= 1) {
                            if (!buttons[before].disabled) { next = buttons[before]; break; }
                        }
                    }
                    if (next && typeof next.focus === 'function') {
                        try { next.focus({ preventScroll: true }); }
                        catch (_focusError) { next.focus(); }
                    }
                }
                button.disabled = true;
                button.textContent = 'Added';
                var product = productById(id);
                button.setAttribute('aria-label', 'Already added ' +
                    (product && product.name ? product.name : ('product ' + id)));
            }

            function actionEntryIndex(id) {
                for (var i = 0; i < draft.action.entries.length; i += 1) {
                    if (draft.action.entries[i].product_id === id) return i;
                }
                return -1;
            }

            function isProductSelect() { return draft.action.kind === 'product_select'; }
            function isOptionSelect() { return draft.action.kind === 'option_select'; }
            function isSelectAction() { return isProductSelect() || isOptionSelect(); }
            // M1 (Select Menu merge): the UI exposes ONE "Select Menu" concept with a
            // per-design choice source; the persisted kind strings stay the exact
            // legacy values (product_select / option_select) so saved designs and the
            // server contract remain byte-compatible.
            function storedKindFromUi() {
                if (!actionKindSelect || actionKindSelect.value !== 'select_menu') return 'buttons';
                return (actionSourceSelect && actionSourceSelect.value === 'options') ? 'option_select' : 'product_select';
            }
            function actionKindDisplay(kind) {
                kind = kind || draft.action.kind;
                return kind === 'option_select' ? 'Select Menu — Options of one selected root product'
                    : (kind === 'product_select' ? 'Select Menu — Products in this design' : 'Buttons');
            }
            function hasMenuLayout() {
                return isSelectAction() && Array.isArray(draft.action.menus) && draft.action.menus.length > 0;
            }
            function selectMenuConfigs() {
                if (!isSelectAction()) return [];
                if (Array.isArray(draft.action.menus) && draft.action.menus.length) return draft.action.menus;
                return [{ placeholder: String(draft.action.placeholder || 'Select…') }];
            }
            function selectMenuLimit() {
                var componentLimits = limits && limits.components || {};
                var value = Number(componentLimits.rows_max);
                return isFinite(value) && value > 0 ? Math.floor(value) : 5;
            }
            function selectOptionsMinimum() {
                var componentLimits = limits && limits.components || {};
                var value = Number(componentLimits.select_options_min);
                return isFinite(value) && value > 0 ? Math.floor(value) : 1;
            }
            function selectOptionsLimit() {
                var componentLimits = limits && limits.components || {};
                var value = Number(componentLimits.select_options_max);
                return isFinite(value) && value > 0 ? Math.floor(value) : 25;
            }
            function actionMenuIndex(entry) {
                var menuCount = selectMenuConfigs().length;
                var value = Number(entry && entry.menu_index);
                return hasMenuLayout() && isFinite(value) && Math.floor(value) === value &&
                    value >= 0 && value < menuCount ? value : 0;
            }
            function actionMenuCounts() {
                var menus = selectMenuConfigs();
                var counts = [];
                for (var i = 0; i < menus.length; i += 1) counts.push(0);
                (draft.action.entries || []).forEach(function (entry) {
                    if (counts.length) counts[actionMenuIndex(entry)] += 1;
                });
                return counts;
            }
            function suggestedActionMenuIndex() {
                var counts = actionMenuCounts();
                var max = selectOptionsLimit();
                for (var i = 0; i < counts.length; i += 1) {
                    if (counts[i] < max) return i;
                }
                return -1;
            }
            function remapMenuIndex(index, from, to) {
                if (index === from) return to;
                if (from < to && index > from && index <= to) return index - 1;
                if (to < from && index >= to && index < from) return index + 1;
                return index;
            }

            // ── Per-menu choice source (Select Menus) ────────────────────────
            // A Select Menu owns its choices: which products it may offer, the
            // local 1…n numbering of its own list, its own count and its own
            // Add choice action. The choice source (products in this design, or
            // the options of one product) stays the existing per-design
            // decision; a NEW menu simply starts from that same source, and no
            // menu ever mixes families.
            var MENU_SOURCE_KEY = 'source';
            function menuSourceOf(menu) {
                // A persisted `option_of_id` IS the source: that is the only
                // field that survives a save, so menus restored from a saved
                // design must not fall back to "products".
                var rootId = menu ? Number(menu.option_of_id) : NaN;
                var source = menu && menu[MENU_SOURCE_KEY];
                if (source === 'products') return { type: 'products', rootId: null };
                if (isFinite(rootId) && rootId > 0) return { type: 'options', rootId: rootId };
                return { type: 'products', rootId: null };
            }
            // Every menu whose choices come from options must name the SAME
            // selected product. Without this the per-menu editors added before
            // a product was chosen would keep offering design products.
            function syncMenuSourcesFromRoot() {
                if (!isSelectAction()) return;
                // selectMenuConfigs() hands back a stand-in when no menu layout
                // exists yet, so materialise it before mutating anything.
                var menus = selectMenuConfigs();
                if (!Array.isArray(draft.action.menus) || !draft.action.menus.length) {
                    draft.action.menus = menus.map(function (menu) {
                        var copy = {};
                        Object.keys(menu).forEach(function (key) { copy[key] = menu[key]; });
                        return copy;
                    });
                    menus = draft.action.menus;
                }
                var useOptions = isOptionSelect() && optionRootId !== null;
                menus.forEach(function (menu) {
                    if (useOptions) {
                        menu[MENU_SOURCE_KEY] = 'options';
                        menu.option_of_id = optionRootId;
                    } else {
                        delete menu[MENU_SOURCE_KEY];
                        delete menu.option_of_id;
                    }
                });
            }
            // The placeholder + (for an option-based menu) its own source root
            // are the only extra persisted menu fields. product_select menus
            // store nothing extra, so existing designs are byte-compatible.
            function draftMenuSource() {
                if (!isOptionSelect() || optionRootId === null) return { type: 'products', rootId: null };
                return { type: 'options', rootId: optionRootId };
            }
            function newMenuConfig(placeholder) {
                var source = draftMenuSource();
                var config = { placeholder: String(placeholder || '') };
                if (source.type === 'options') config.option_of_id = source.rootId;
                return config;
            }
            var lastMenuOptionSource = null;
            // Server-resolved option labels from the most recent successful
            // Preview, keyed by "<product_id>:<entry index>". The Designer only
            // ever DISPLAYS these; currency names/emoji and the 100-character
            // limit are decided once, by the resolver that publication reuses.
            var lastResolvedLabels = null;
            var menuOptionSource = null;
            var menuOptionSourceSequence = 0;
            var menuSourceStatus = '';

            function menuOptionRoots() {
                var roots = rosterRootIds();
                if (isOptionSelect() && optionRootId !== null && roots.indexOf(optionRootId) === -1) {
                    roots = roots.concat([optionRootId]);
                }
                return roots;
            }
            function refreshMenuOptionSource() {
                // One family read per distinct root; the menus that share it
                // reuse the same result, so no N+1 and no mixed families.
                var needed = null;
                if (isSelectAction()) {
                    selectMenuConfigs().forEach(function (menu) {
                        var source = menuSourceOf(menu);
                        if (needed === null && source.type === 'options') needed = source.rootId;
                    });
                }
                if (needed === null) {
                    lastMenuOptionSource = null;
                    menuOptionSource = null;
                    menuOptionSourceSequence += 1;
                    menuSourceStatus = '';
                    return Promise.resolve(null);
                }
                if (lastMenuOptionSource === needed && menuOptionSource !== null) return Promise.resolve(menuOptionSource);
                lastMenuOptionSource = needed;
                menuOptionSource = null;
                var sequence = ++menuOptionSourceSequence;
                menuSourceStatus = 'Loading the choices for this menu…';
                return ctx.fetchJSON('/api/shop-publisher/products/' + needed + '/options').then(function (data) {
                    if (destroyed || ctx.isDestroyed() || sequence !== menuOptionSourceSequence) return null;
                    if (!data || !data.success || !data.root || data.root.id !== needed) {
                        throw new Error('The options for this menu could not be loaded.');
                    }
                    menuOptionSource = Array.isArray(data.options) ? data.options.filter(function (row) {
                        return row && Number(row.option_of_id) === needed;
                    }) : [];
                    menuSourceStatus = menuOptionSource.length
                        ? menuOptionSource.length + ' option(s) available for this menu.'
                        : 'This product has no options yet. Add them on the Shop page, then reload this design.';
                    renderActionEntries();
                    return menuOptionSource;
                }).catch(function (error) {
                    if (destroyed || ctx.isDestroyed() || sequence !== menuOptionSourceSequence) return null;
                    menuOptionSource = [];
                    menuSourceStatus = error && error.message ? error.message : 'The options for this menu could not be loaded.';
                    renderActionEntries();
                    return null;
                });
            }
            // The products one menu may offer. A choice already used by ANOTHER
            // menu stays out (existing duplicate-entry rule); the menu's own
            // choices are always shown so they can be inspected and edited.
            function menuAvailableIds(menu, menuIndex, entries) {
                var source = menuSourceOf(menu);
                if (source.type === 'options') {
                    if (menuOptionSource === null) return [];
                    return menuOptionSource.filter(function (row) {
                        return row && Number(row.option_of_id) === source.rootId;
                    }).map(function (row) { return row.id; });
                }
                return draft.products.filter(function (id) {
                    return isRootProduct(productById(id));
                });
            }
            function menuProductRow(menu, id) {
                var source = menuSourceOf(menu);
                if (source.type === 'options' && menuOptionSource) {
                    for (var i = 0; i < menuOptionSource.length; i += 1) {
                        if (menuOptionSource[i].id === id) return menuOptionSource[i];
                    }
                }
                return productById(id);
            }
            // The inline-price preview NEVER formats currency itself.
            //
            // A guild can rename its currencies and pick its own emoji
            // (utils/currency.get_currency_config()), and the catalog payload
            // deliberately carries no currency at all, so any local formatter
            // would be a second, drift-prone implementation — hardcoding
            // "Coins"/"🪙" was exactly that bug. Instead we read the label the
            // SERVER already resolved for this very choice via preview_design(),
            // which is the same resolver publication uses, so the line the author
            // reads is byte-for-byte the line members will see.
            function resolvedPreviewLabel(entry, index) {
                var map = lastResolvedLabels;
                if (!map) return null;
                var key = String(entry.product_id) + ':' + String(index);
                return Object.prototype.hasOwnProperty.call(map, key) ? map[key] : null;
            }
            function labelPricePreview(entry, index) {
                var resolved = resolvedPreviewLabel(entry, index);
                if (resolved === null) {
                    return 'The label is resolved by the server preview, so it always uses this server’s own currency names and emoji. Run Design Check to see the exact text.';
                }
                return 'Shown as “' + resolved + '” (description unchanged).';
            }
            function menuEntries(menuIndex) {
                return (draft.action.entries || []).map(function (entry, index) {
                    return { entry: entry, index: index };
                }).filter(function (row) {
                    return actionMenuIndex(row.entry) === menuIndex;
                });
            }
            function menuChoiceLabel(menu, id) {
                var product = menuProductRow(menu, id);
                return product ? (product.name || ('#' + id)) : ('Product #' + id);
            }
            function menuIndexFromTarget(target, container) {
                var node = target;
                while (node && node !== container && !(node.getAttribute && node.getAttribute('data-action-menu') !== null)) {
                    node = node.parentNode;
                }
                if (!node || node === container || !node.getAttribute) return -1;
                var index = parseInt(node.getAttribute('data-action-menu'), 10);
                return isFinite(index) ? index : -1;
            }

            // Adding a choice is a per-menu action now: the menu's own Add row
            // carries the product picker and the button, and the choice lands
            // at the end of THAT menu's list.
            function addMenuChoice(menuIndex, productSelect) {
                if (!isSelectAction()) return;
                var menus = selectMenuConfigs();
                if (!isFinite(menuIndex) || menuIndex < 0 || menuIndex >= menus.length) return;
                var rawId = productSelect ? String(productSelect.value || '') : '';
                if (!rawId) {
                    if (actionValidationLine) actionValidationLine.textContent = 'Choose a product for Select Menu ' + (menuIndex + 1) + ' first.';
                    return;
                }
                var id = parseInt(rawId, 10);
                if (!isFinite(id) || actionEntryIndex(id) !== -1) return;
                var menu = menus[menuIndex];
                if (!hasMenuLayout()) {
                    draft.action.menus = menus.map(function (sourceMenu) {
                        return { placeholder: String(sourceMenu && sourceMenu.placeholder || '') };
                    });
                    delete draft.action.placeholder;
                    (draft.action.entries || []).forEach(function (entry) { entry.menu_index = 0; });
                }
                if (actionMenuCounts()[menuIndex] >= selectOptionsLimit()) return;
                var source = menuSourceOf(menu);
                if (source.type === 'options') {
                    var isOption = menuOptionSource && menuOptionSource.some(function (row) {
                        return row.id === id && Number(row.option_of_id) === source.rootId;
                    });
                    if (!isOption) return;
                } else if (!isRostered(id) || !isRootProduct(productById(id))) {
                    return;
                }
                var entry = { product_id: id, label: '', emoji: '', description: '', menu_index: menuIndex };
                draft.action.entries.push(entry);
                actionMenuTargetIndex = menuIndex;
                renderActionEntries();
                showActionContext(draft.action.entries.length - 1);
                invalidatePreview();
                if (actionValidationLine) {
                    actionValidationLine.textContent = 'Choice added to Select Menu ' + (menuIndex + 1) +
                        ' as choice ' + actionMenuCounts()[menuIndex] + '.';
                }
            }

            // Add all remaining choices of ONE menu, honouring Discord's 25
            // options per menu. Nothing is deleted and nothing crosses menus.
            function addAllMenuChoices(menuIndex) {
                if (!isSelectAction()) return;
                var menus = selectMenuConfigs();
                if (!isFinite(menuIndex) || menuIndex < 0 || menuIndex >= menus.length) return;
                if (!hasMenuLayout()) {
                    draft.action.menus = menus.map(function (sourceMenu) {
                        return { placeholder: String(sourceMenu && sourceMenu.placeholder || '') };
                    });
                    delete draft.action.placeholder;
                    (draft.action.entries || []).forEach(function (entry) { entry.menu_index = 0; });
                }
                var menu = menus[menuIndex];
                var limit = selectOptionsLimit();
                var available = menuAvailableIds(menu, menuIndex, draft.action.entries)
                    .filter(function (id) { return actionEntryIndex(id) === -1; });
                var added = 0;
                for (var i = 0; i < available.length; i += 1) {
                    if (actionMenuCounts()[menuIndex] >= limit) break;
                    draft.action.entries.push({
                        product_id: available[i], label: '', emoji: '', description: '',
                        menu_index: menuIndex,
                    });
                    added += 1;
                }
                actionMenuTargetIndex = menuIndex;
                renderActionEntries();
                invalidatePreview();
                var count = actionMenuCounts()[menuIndex];
                var message = added
                    ? 'Added ' + added + ' choice(s) to Select Menu ' + (menuIndex + 1) + ' — ' + count + '/' + limit + '.'
                    : 'Nothing left to add to Select Menu ' + (menuIndex + 1) + '.';
                if (count >= limit) message += ' This menu is full (' + limit + '/' + limit + '); remove a choice to add another.';
                else if (available.length > added) message += ' The rest did not fit.';
                if (actionValidationLine) actionValidationLine.textContent = message;
                setStatus(message);
            }

            function renderSelectMenuSettings() {
                if (!actionMenuSettingsList) return;
                clear(actionMenuSettingsList);
                if (!isSelectAction()) return;

                var menus = selectMenuConfigs();
                var counts = actionMenuCounts();
                var maxOptions = selectOptionsLimit();
                var maxMenus = selectMenuLimit();
                if (actionMenuCountLabel) {
                    actionMenuCountLabel.textContent = menus.length + ' of ' + maxMenus + ' Select Menus';
                }
                if (actionAddMenuButton) {
                    actionAddMenuButton.hidden = false;
                    actionAddMenuButton.disabled = menus.length >= maxMenus;
                    actionAddMenuButton.textContent = menus.length >= maxMenus
                        ? 'Discord menu limit reached' : 'Add Select Menu';
                }
                if (actionMenuHint) actionMenuHint.textContent =
                    'Every Select Menu has its own choice list, its own numbering and its own Add choice action. ' +
                    'Discord allows ' + selectOptionsMinimum() + '–' + maxOptions + ' choices per menu and up to ' +
                    maxMenus + ' menus per message.' +
                    (isOptionSelect()
                        ? ' A Select Menu of product options can only offer ONE product family, so every menu here ' +
                          'offers the options of the product chosen under “Options of”. Adding a menu adds another ' +
                          'menu for that same product’s options (for example a second row for a long option list); ' +
                          'options from a different product family cannot be mixed into one Select action.'
                        : '');

                menus.forEach(function (menu, index) {
                    actionMenuSettingsList.appendChild(renderMenuGroup(menu, index, counts, maxOptions, menus, maxMenus));
                });
            }

            function renderMenuGroup(menu, index, counts, maxOptions, menus, maxMenus) {
                var item = make(doc, 'li', 'sd-action-menu');
                item.setAttribute('data-action-menu', String(index));
                var heading = make(doc, 'div', 'sd-action-menu-heading');
                heading.appendChild(make(doc, 'strong', 'sd-action-menu-title', 'Select Menu ' + (index + 1)));
                heading.appendChild(make(doc, 'span', 'sd-action-menu-count',
                    counts[index] + '/' + maxOptions + ' choices'));
                var source = menuSourceOf(menu);
                if (source.type === 'options') {
                    var menuName = productById(source.rootId);
                    heading.appendChild(make(doc, 'span', 'sd-action-menu-source',
                        'Choices: ' + (menuName ? (menuName.name || ('#' + source.rootId)) : ('product #' + source.rootId)) + ' options'));
                }
                item.appendChild(heading);
                if (isOptionSelect() && source.type !== 'options') {
                    // Never leave a menu implying it knows its source when it does
                    // not. This is repairable, not fatal: choosing the product
                    // under “Options of” records it for the next save.
                    item.appendChild(make(doc, 'div', 'sd-action-menu-warning',
                        'This menu does not record which product’s options it offers yet. ' +
                        'Choose the product under “Options of” and save to record it. ' +
                        'The choices themselves are kept either way.'));
                }

                var placeholderLabel = make(doc, 'label', 'sd-action-field-label', 'Placeholder');
                var placeholder = make(doc, 'input', 'form-input sd-action-input');
                placeholder.type = 'text';
                placeholder.maxLength = 150;
                placeholder.value = String(menu && menu.placeholder || '');
                placeholder.placeholder = 'Select Menu ' + (index + 1) + '…';
                placeholder.setAttribute('data-menu-field', 'placeholder');
                placeholder.setAttribute('data-menu-index', String(index));
                placeholder.setAttribute('aria-label', 'Select Menu ' + (index + 1) + ' placeholder');
                placeholderLabel.appendChild(placeholder);
                item.appendChild(placeholderLabel);

                var controls = make(doc, 'div', 'sd-action-menu-controls');
                [
                    { operation: 'up', label: '↑', title: 'Move Select Menu up', disabled: index === 0 },
                    { operation: 'down', label: '↓', title: 'Move Select Menu down', disabled: index === menus.length - 1 },
                    { operation: 'remove', label: 'Remove menu', title: 'Remove Select Menu', disabled: menus.length <= 1 },
                ].forEach(function (control) {
                    var button = make(doc, 'button', 'btn btn-secondary sd-action-button', control.label);
                    button.type = 'button';
                    button.disabled = control.disabled;
                    button.title = control.title;
                    button.setAttribute('data-menu-operation', control.operation);
                    button.setAttribute('data-menu-index', String(index));
                    controls.appendChild(button);
                });
                item.appendChild(controls);

                // This menu's own ordered choice list: 1…n, local numbering.
                var choiceList = make(doc, 'ol', 'sd-action-menu-choices');
                choiceList.setAttribute('data-menu-choices', String(index));
                choiceList.setAttribute('aria-label', 'Choices in Select Menu ' + (index + 1));
                var rows = menuEntries(index);
                if (!rows.length) {
                    choiceList.appendChild(make(doc, 'li', 'sd-action-menu-empty',
                        'No choices yet. Add the first choice below.'));
                }
                rows.forEach(function (row, localIndex) {
                    // `row.index` is the position in the flat draft entry list
                    // (used for editing); the VISIBLE number is the menu-local
                    // one, so every menu counts 1…n on its own.
                    choiceList.appendChild(renderMenuChoice(menu, index, row.entry, localIndex, rows.length, row.index));
                });
                item.appendChild(choiceList);

                // This menu's own Add choice action.
                var addRow = make(doc, 'div', 'sd-action-menu-add-row');
                var pickerLabel = make(doc, 'label', 'sd-action-field-label', 'Add choice to Select Menu ' + (index + 1));
                var picker = make(doc, 'select', 'form-input sd-action-input');
                picker.setAttribute('data-menu-product', String(index));
                picker.setAttribute('aria-label', 'Product to add to Select Menu ' + (index + 1));
                var full = counts[index] >= maxOptions;
                var availableIds = menuAvailableIds(menu, index, []).filter(function (id) {
                    return actionEntryIndex(id) === -1;
                });
                var promptText;
                if (full) promptText = 'This menu is full (' + maxOptions + '/' + maxOptions + ')';
                else if (source.type === 'options' && menuOptionSource === null) promptText = 'Loading choices…';
                else if (!availableIds.length) {
                    promptText = source.type === 'options'
                        ? 'No more options to add'
                        : 'Add products to this design first';
                } else promptText = 'Choose a product…';
                var prompt = make(doc, 'option', '', promptText);
                prompt.value = '';
                picker.appendChild(prompt);
                availableIds.forEach(function (id) {
                    if (full) return;
                    var option = make(doc, 'option', '', menuChoiceLabel(menu, id));
                    option.value = String(id);
                    picker.appendChild(option);
                });
                picker.disabled = full || !availableIds.length;
                pickerLabel.appendChild(picker);
                addRow.appendChild(pickerLabel);

                var addButton = make(doc, 'button', 'btn btn-secondary sd-action-button', 'Add choice');
                addButton.type = 'button';
                addButton.setAttribute('data-menu-add-choice', String(index));
                addButton.disabled = picker.disabled;
                addButton.title = 'Add the chosen product as the next choice of Select Menu ' + (index + 1);
                addRow.appendChild(addButton);

                var addAll = make(doc, 'button', 'btn btn-secondary sd-action-button', 'Add all remaining');
                addAll.type = 'button';
                addAll.setAttribute('data-menu-add-all', String(index));
                addAll.disabled = full || !availableIds.length;
                addAll.title = 'Add every remaining product to Select Menu ' + (index + 1) +
                    ' until Discord’s ' + maxOptions + '-choice limit';
                addRow.appendChild(addAll);
                item.appendChild(addRow);

                if (full) {
                    item.appendChild(make(doc, 'div', 'sd-action-full-note',
                        'Select Menu ' + (index + 1) + ' is full at Discord’s ' + maxOptions +
                        '-choice limit. Remove a choice to add another.'));
                } else if (source.type === 'options' && menuSourceStatus) {
                    item.appendChild(make(doc, 'div', 'sd-muted', menuSourceStatus));
                }
                return item;
            }

            // One choice row. The same entry pipeline as before (label,
            // description, emoji, order, remove); only the presentation is now
            // collapsible so a 20-choice menu stays scannable. Collapsing is
            // pure view state and never touches the choice's data.
            function renderMenuChoice(menu, menuIndex, entry, localIndex, menuTotal, entryIndex) {
                var product = menuProductRow(menu, entry.product_id);
                var details = make(doc, 'details', 'sd-action-choice');
                details.setAttribute('data-choice-product-id', String(entry.product_id));
                if (expandedChoices[String(entry.product_id)]) details.setAttribute('open', '');
                var summary = make(doc, 'summary');
                summary.appendChild(make(doc, 'span', 'sd-action-index', String(localIndex + 1) + '.'));
                summary.appendChild(make(doc, 'span', 'sd-action-choice-label',
                    entry.label ? entry.label + ' — ' + (product ? (product.name || ('#' + entry.product_id)) : ('Product #' + entry.product_id))
                        : (product ? (product.name || ('#' + entry.product_id)) : ('Product #' + entry.product_id))));
                details.appendChild(summary);
                details.appendChild(renderActionEntry(entry, entryIndex === undefined ? localIndex : entryIndex));
                return details;
            }

            function refreshSelectMenuOrderDom() {
                if (!actionMenuSettingsList || !isSelectAction()) return;
                var menus = selectMenuConfigs();
                var counts = actionMenuCounts();
                var maxOptions = selectOptionsLimit();
                var maxMenus = selectMenuLimit();
                if (actionMenuCountLabel) actionMenuCountLabel.textContent = menus.length + ' of ' + maxMenus + ' Select Menus';
                if (actionAddMenuButton) {
                    actionAddMenuButton.hidden = false;
                    actionAddMenuButton.disabled = menus.length >= maxMenus;
                    actionAddMenuButton.textContent = menus.length >= maxMenus
                        ? 'Discord menu limit reached' : 'Add Select Menu';
                }
                if (actionMenuHint) actionMenuHint.textContent =
                    'Every Select Menu has its own choice list, its own numbering and its own Add choice action. ' +
                    'Discord allows ' + selectOptionsMinimum() + '–' + maxOptions + ' choices per menu and up to ' +
                    maxMenus + ' menus per message.' +
                    (isOptionSelect()
                        ? ' A Select Menu of product options can only offer ONE product family, so every menu here ' +
                          'offers the options of the product chosen under “Options of”. Adding a menu adds another ' +
                          'menu for that same product’s options (for example a second row for a long option list); ' +
                          'options from a different product family cannot be mixed into one Select action.'
                        : '');
                menus.forEach(function (menu, index) {
                    var item = actionMenuSettingsList.children[index];
                    if (!item) return;
                    item.setAttribute('data-action-menu', String(index));
                    var title = item.querySelector('.sd-action-menu-title');
                    if (title) title.textContent = 'Select Menu ' + (index + 1);
                    var count = item.querySelector('.sd-action-menu-count');
                    if (count) count.textContent = counts[index] + '/' + maxOptions + ' choices';
                    var placeholder = item.querySelector('[data-menu-field="placeholder"]');
                    if (placeholder) {
                        placeholder.value = String(menu && menu.placeholder || '');
                        placeholder.placeholder = 'Select Menu ' + (index + 1) + '…';
                        placeholder.setAttribute('data-menu-index', String(index));
                        placeholder.setAttribute('aria-label', 'Select Menu ' + (index + 1) + ' placeholder');
                    }
                    var controls = item.querySelectorAll('[data-menu-operation]');
                    for (var controlIndex = 0; controlIndex < controls.length; controlIndex += 1) {
                        var control = controls[controlIndex];
                        var operation = control.getAttribute('data-menu-operation');
                        control.setAttribute('data-menu-index', String(index));
                        control.disabled = operation === 'up' ? index === 0
                            : (operation === 'down' ? index === menus.length - 1 : menus.length <= 1);
                    }
                });
            }

            function refreshActionEntryOrderDom() {
                if (!actionEntryList) return;
                var entries = draft.action.entries || [];
                var hasMultipleMenus = isSelectAction() && selectMenuConfigs().length > 1;
                var counts = actionMenuCounts();
                var menuPositions = counts.map(function () { return 0; });
                entries.forEach(function (entry, index) {
                    var item = actionEntryList.children[index];
                    if (!item) return;
                    item.setAttribute('data-action-entry', String(index));
                    item.setAttribute('data-action-product-id', String(entry.product_id));
                    var position = item.querySelector('.sd-action-index');
                    if (position) position.textContent = String(index + 1) + '.';
                    var controls = item.querySelectorAll('[data-action-operation]');
                    for (var controlIndex = 0; controlIndex < controls.length; controlIndex += 1) {
                        var control = controls[controlIndex];
                        var operation = control.getAttribute('data-action-operation');
                        control.setAttribute('data-action-index', String(index));
                        control.disabled = operation === 'up' ? index === 0
                            : (operation === 'down' ? index === entries.length - 1 : false);
                    }
                    if (!hasMultipleMenus) return;
                    var menuIndex = actionMenuIndex(entry);
                    menuPositions[menuIndex] += 1;
                    var badge = item.querySelector('.sd-action-menu-badge');
                    if (badge) badge.textContent = 'Select Menu ' + (menuIndex + 1) + ' · Choice ' + menuPositions[menuIndex];
                    var assignment = item.querySelector('[data-action-field="menu_index"]');
                    if (assignment) {
                        for (var optionIndex = 0; optionIndex < assignment.children.length; optionIndex += 1) {
                            var option = assignment.children[optionIndex];
                            option.value = String(optionIndex);
                            option.textContent = 'Select Menu ' + (optionIndex + 1) +
                                ' (' + counts[optionIndex] + '/' + selectOptionsLimit() + ')';
                            option.disabled = optionIndex !== menuIndex && counts[optionIndex] >= selectOptionsLimit();
                        }
                        assignment.value = String(menuIndex);
                    }
                });
            }

            function updateActionControls(skipMenuList) {
                var productSelectMode = isProductSelect();
                var optionSelectMode = isOptionSelect();
                var menus = selectMenuConfigs();
                var menuCount = menus.length;
                var hasMultipleMenus = menuCount > 1;
                if (actionKindSelect) actionKindSelect.value = draft.action.kind === 'buttons' ? 'buttons' : 'select_menu';
                if (actionSourceSelect) {
                    actionSourceSelect.value = optionSelectMode ? 'options' : 'products';
                    actionSourceSelect.hidden = !isSelectAction();
                }
                if (actionSourceLabel) actionSourceLabel.hidden = !isSelectAction();
                if (actionSourceHint) actionSourceHint.hidden = !isSelectAction();
                if (actionRequireConfirmation) actionRequireConfirmation.checked = draft.action.require_confirmation === true;
                if (actionTitle) actionTitle.textContent = isSelectAction() ? 'Select Menu' : 'Purchase buttons';
                if (actionHelp) actionHelp.textContent = optionSelectMode
                    ? 'Members get a dropdown of one product’s options. Add the options to each Select Menu; the product itself is never a choice, and every choice buys only itself through the existing Shop purchase.'
                    : (productSelectMode
                        ? 'Members get a dropdown of the products in this design; choosing one buys that product. Each Select Menu keeps its own list of choices.'
                        : 'Members get one green button per product in this design. Button labels accept Unicode emoji or a Discord custom emoji token such as <:name:id> or <a:name:id>, with or without surrounding text. This only configures the action and never executes a purchase.');
                // The shared "product in this design + Add" row belongs to
                // Buttons only. Each Select Menu owns its own Add choice row.
                if (actionButtonRow) actionButtonRow.hidden = isSelectAction();
                if (actionAddButton) actionAddButton.textContent = 'Add button';
                if (actionEntryLabel) actionEntryLabel.textContent = 'Product in this design';
                if (actionOptionRootRow) actionOptionRootRow.hidden = !optionSelectMode;
                if (actionSelectSettings) actionSelectSettings.hidden = !isSelectAction();
                if (actionEntryList) actionEntryList.hidden = isSelectAction();
                refreshMenuOptionSource();
                if (!skipMenuList) renderSelectMenuSettings();
                if (actionEntryList) actionEntryList.setAttribute('aria-label',
                    isSelectAction() ? 'Ordered Select Menu entries' : 'Ordered purchase button entries');
                return hasMultipleMenus;
            }

            function addSelectMenu() {
                if (!isSelectAction()) return;
                var menus = selectMenuConfigs();
                if (menus.length >= selectMenuLimit()) return;
                if (!hasMenuLayout()) {
                    draft.action.menus = menus.map(function (menu) {
                        return { placeholder: String(menu && menu.placeholder || '') };
                    });
                    delete draft.action.placeholder;
                    (draft.action.entries || []).forEach(function (entry) { entry.menu_index = 0; });
                }
                draft.action.menus.push(newMenuConfig(
                    'Select Menu ' + (draft.action.menus.length + 1) + '…'));
                actionMenuTargetIndex = draft.action.menus.length - 1;
                renderActionEntries();
                // A brand-new menu starts empty, so its own choice source may
                // not be loaded yet: load it now instead of silently offering
                // nothing while the menu looks ready.
                if (lastMenuOptionSource === null) refreshMenuOptionSource();
                invalidatePreview('Select Menu added. Add its choices to that menu.');
                if (actionValidationLine) actionValidationLine.textContent =
                    'Select Menu added. Add its choices to that menu.';
            }

            function reorderSelectMenu(index, direction, button) {
                if (!hasMenuLayout()) return false;
                var from = index;
                var to = index + direction;
                if (to < 0 || to >= draft.action.menus.length) return false;
                var item = actionMenuSettingsList && actionMenuSettingsList.children[index];
                if (!item) return false;
                var viewState = captureViewState(button || item);
                var hadFocus = item.contains(activeElement());
                var menu = draft.action.menus.splice(from, 1)[0];
                draft.action.menus.splice(to, 0, menu);
                // Read every assignment BEFORE rewriting any: actionMenuIndex()
                // validates against the NEW menu list, so remapping in place
                // would silently drop the choices of the moved menu.
                var assignments = (draft.action.entries || []).map(function (entry) {
                    var raw = Number(entry && entry.menu_index);
                    return isFinite(raw) && Math.floor(raw) === raw && raw >= 0
                        ? raw : 0;
                });
                (draft.action.entries || []).forEach(function (entry, entryIndex) {
                    entry.menu_index = remapMenuIndex(assignments[entryIndex], from, to);
                });
                actionMenuTargetIndex = remapMenuIndex(actionMenuTargetIndex, from, to);
                // Re-render rather than shuffling DOM nodes: every group's
                // "choices belong to menu N" labels, local numbering and the
                // controls' indices must all agree with the new order.
                renderActionEntries(true);
                refreshSelectMenuOrderDom();
                refreshActionEntryOrderDom();
                item = actionMenuSettingsList.children[to] || item;
                invalidatePreview('Select Menu order changed.');
                if (actionValidationLine) actionValidationLine.textContent = 'Select Menu order changed.';
                restoreViewState(viewState, hadFocus ? preferredRowControl(item, 'data-menu-operation', direction < 0 ? 'up' : 'down') : null);
                return true;
            }

            function removeSelectMenu(index) {
                if (!hasMenuLayout() || draft.action.menus.length <= 1 ||
                        index < 0 || index >= draft.action.menus.length) return false;
                var maxOptions = selectOptionsLimit();
                var oldCounts = actionMenuCounts();
                var movingCount = oldCounts[index];
                var remainingCapacity = 0;
                oldCounts.forEach(function (count, menuIndex) {
                    if (menuIndex !== index) remainingCapacity += Math.max(0, maxOptions - count);
                });
                if (movingCount > remainingCapacity) {
                    var blocked = 'This menu has ' + movingCount + ' choices and the remaining menus do not have enough room. Reassign or remove choices first; Discord allows up to ' + maxOptions + ' choices per menu.';
                    if (actionValidationLine) actionValidationLine.textContent = blocked;
                    if (previewStatus) previewStatus.textContent = blocked;
                    return false;
                }
                var oldIndexes = (draft.action.entries || []).map(actionMenuIndex);
                draft.action.menus.splice(index, 1);
                var nextCounts = [];
                for (var i = 0; i < draft.action.menus.length; i += 1) nextCounts.push(0);
                var moving = [];
                draft.action.entries.forEach(function (entry, entryIndex) {
                    var oldIndex = oldIndexes[entryIndex];
                    if (oldIndex === index) {
                        moving.push(entry);
                    } else {
                        var nextIndex = oldIndex > index ? oldIndex - 1 : oldIndex;
                        entry.menu_index = nextIndex;
                        nextCounts[nextIndex] += 1;
                    }
                });
                moving.forEach(function (entry) {
                    var target = nextCounts.findIndex(function (count) { return count < maxOptions; });
                    if (target >= 0) {
                        entry.menu_index = target;
                        nextCounts[target] += 1;
                    }
                });
                if (actionMenuTargetIndex === index) actionMenuTargetIndex = Math.min(index, draft.action.menus.length - 1);
                else if (actionMenuTargetIndex > index) actionMenuTargetIndex -= 1;
                renderActionEntries();
                invalidatePreview('Select Menu removed. Its choices were reassigned without changing product IDs.');
                if (actionValidationLine) actionValidationLine.textContent =
                    'Select Menu removed. Its choices were reassigned without changing product IDs.';
                return true;
            }

            function rosterRootIds() {
                return draft.products.filter(function (id) {
                    return isRootProduct(productById(id));
                });
            }

            // One action entry's edit form. Used by the Buttons list and by
            // every Select Menu's own choice list, so the two never drift.
            function renderActionEntry(entry, index) {
                var optionSelectMode = isOptionSelect();
                var productSelectMode = isProductSelect();
                var hasMultipleMenus = isSelectAction() && selectMenuConfigs().length > 1;
                var menuChoiceLimit = selectOptionsLimit();
                var menuCount = selectMenuConfigs().length;
                var product = productById(entry.product_id);
                if (!product && menuOptionSource) {
                    for (var k = 0; k < menuOptionSource.length; k += 1) {
                        if (menuOptionSource[k].id === entry.product_id) product = menuOptionSource[k];
                    }
                }
                var item = make(doc, 'div', 'sd-action-entry');
                item.setAttribute('data-action-entry', String(index));
                item.setAttribute('data-action-product-id', String(entry.product_id));
                var heading = make(doc, 'div', 'sd-action-entry-heading');
                heading.appendChild(make(doc, 'span', 'sd-action-index', String(index + 1) + '.'));
                heading.appendChild(make(doc, 'strong', 'sd-action-product', product ? (product.name || ('#' + entry.product_id)) : ('Product #' + entry.product_id)));
                heading.appendChild(make(doc, 'span', 'sd-action-product-id', (optionSelectMode ? 'Option ID ' : 'Product ID ') + entry.product_id));
                if (hasMultipleMenus) {
                    var entryMenu = actionMenuIndex(entry);
                    var menuPosition = 0;
                    for (var prior = 0; prior <= index; prior += 1) {
                        if (actionMenuIndex(draft.action.entries[prior]) === entryMenu) menuPosition += 1;
                    }
                    heading.appendChild(make(doc, 'span', 'sd-action-menu-badge',
                        'Select Menu ' + (entryMenu + 1) + ' · Choice ' + menuPosition));
                }
                if (!optionSelectMode && !isRostered(entry.product_id)) {
                    var orphan = make(doc, 'span', 'sd-action-orphan', 'Not in this design');
                    orphan.title = 'This product is no longer in the design’s product list. The choice itself is unchanged.';
                    heading.appendChild(orphan);
                }
                item.appendChild(heading);

                if (hasMultipleMenus) {
                    var assignedMenuIndex = actionMenuIndex(entry);
                    var menuAssignmentLabel = make(doc, 'label', 'sd-action-field-label', 'Select Menu');
                    var menuAssignment = make(doc, 'select', 'form-input sd-action-input');
                    var currentCounts = actionMenuCounts();
                    for (var groupIndex = 0; groupIndex < menuCount; groupIndex += 1) {
                        var groupOption = make(doc, 'option', '', 'Select Menu ' + (groupIndex + 1) + ' (' + currentCounts[groupIndex] + '/' + menuChoiceLimit + ')');
                        groupOption.value = String(groupIndex);
                        groupOption.disabled = groupIndex !== assignedMenuIndex && currentCounts[groupIndex] >= menuChoiceLimit;
                        menuAssignment.appendChild(groupOption);
                    }
                    menuAssignment.value = String(assignedMenuIndex);
                    menuAssignment.setAttribute('data-action-field', 'menu_index');
                    menuAssignment.setAttribute('aria-label', 'Select Menu for ' + (product ? product.name : ('product ' + entry.product_id)));
                    menuAssignmentLabel.appendChild(menuAssignment);
                    item.appendChild(menuAssignmentLabel);
                }

                var labelLabel = make(doc, 'label', 'sd-action-field-label', isSelectAction() ? (optionSelectMode ? 'Option label (optional)' : 'Select label (optional)') : 'Button label (optional)');
                var labelInput = make(doc, 'input', 'form-input sd-action-input');
                labelInput.type = 'text'; labelInput.value = entry.label || '';
                labelInput.placeholder = optionSelectMode ? '{{product.name}} — {{product.price}} {{product.currency}}' : (productSelectMode ? '{{product.name}}' : 'Buy {{product.name}}');
                if (!isSelectAction()) labelInput.title = 'Use a custom Discord token such as <:name:id> or <a:name:id> to add a custom button emoji; an emoji-only label is supported.';
                labelInput.setAttribute('data-action-field', 'label');
                labelInput.setAttribute('aria-label', (isSelectAction() ? 'Select label for ' : 'Button label for ') + (product ? product.name : ('product ' + entry.product_id)));
                labelLabel.appendChild(labelInput); item.appendChild(labelLabel);

                if (isSelectAction()) {
                    var descriptionLabel = make(doc, 'label', 'sd-action-field-label', 'Description (optional)');
                    var descriptionInput = make(doc, 'input', 'form-input sd-action-input');
                    descriptionInput.type = 'text'; descriptionInput.value = entry.description || '';
                    descriptionInput.placeholder = 'Optional select description';
                    descriptionInput.setAttribute('data-action-field', 'description');
                    descriptionInput.setAttribute('aria-label', 'Select description for ' + (product ? product.name : ('product ' + entry.product_id)));
                    descriptionLabel.appendChild(descriptionInput); item.appendChild(descriptionLabel);
                }

                var emojiLabel = make(doc, 'label', 'sd-action-field-label', 'Emoji (optional)');
                var emojiInput = make(doc, 'input', 'form-input sd-action-input');
                emojiInput.type = 'text'; emojiInput.value = entry.emoji || '';
                emojiInput.placeholder = isSelectAction() ? '🪙  or  <:name:id>' : 'Emoji';
                emojiInput.setAttribute('data-action-field', 'emoji');
                // Discord renders an option's icon from this SEPARATE `emoji`
                // property. Emoji typed into the label or the description is
                // only ever text there, which is why they must be kept apart.
                emojiInput.title = isSelectAction()
                    ? 'This is the icon Discord shows next to the choice. Paste a Unicode emoji (🪙) or a custom emoji token (<:name:id> / <a:name:id>). Emoji typed into the label are moved here automatically; emoji in the description are shown as plain text.'
                    : 'This is the icon Discord shows on the button. Paste a Unicode emoji (🪙) or a custom emoji token (<:name:id> / <a:name:id>).';
                emojiInput.setAttribute('aria-label', (isSelectAction() ? 'Select emoji for ' : 'Button emoji for ') + (product ? product.name : ('product ' + entry.product_id)));
                emojiLabel.appendChild(emojiInput); item.appendChild(emojiLabel);
                if (isSelectAction()) {
                    item.appendChild(make(doc, 'div', 'sd-muted sd-action-emoji-hint',
                        'The Emoji field is what Discord renders. A custom emoji token left in the label is moved here automatically; a description has no icon of its own, so emoji typed there are shown as text.'));

                    // Optional inline price: appends the authoritative price
                    // line to THIS choice's label. The description is never
                    // touched, and a label that would exceed Discord's limit is
                    // reported instead of being truncated.
                    var priceRow = make(doc, 'label', 'sd-action-checkbox sd-action-price-toggle');
                    var priceInput = make(doc, 'input');
                    priceInput.type = 'checkbox';
                    priceInput.checked = entry.price_in_label === true;
                    priceInput.setAttribute('data-action-field', 'price_in_label');
                    priceInput.setAttribute('aria-label', 'Show the price in this choice’s label');
                    priceRow.appendChild(priceInput);
                    priceRow.appendChild(doc.createTextNode(' Show price in label'));
                    priceRow.title = 'Adds the product price to the choice label, for example “Black — 200 🪙 Coins”. The description stays exactly as you wrote it.';
                    item.appendChild(priceRow);
                    if (priceInput.checked) {
                        item.appendChild(make(doc, 'div', 'sd-muted sd-action-price-preview',
                            labelPricePreview(entry, index)));
                    }
                }

                var controls = make(doc, 'div', 'sd-action-controls');
                [
                    { action: 'up', label: '↑', title: 'Move choice up', disabled: index === 0 },
                    { action: 'down', label: '↓', title: 'Move choice down', disabled: index === draft.action.entries.length - 1 },
                    { action: 'remove', label: 'Remove', title: 'Remove this choice', disabled: false },
                ].forEach(function (control) {
                    var button = make(doc, 'button', 'btn btn-secondary sd-action-button', control.label);
                    button.type = 'button'; button.disabled = control.disabled; button.title = control.title;
                    button.setAttribute('data-action-operation', control.action);
                    button.setAttribute('data-action-index', String(index));
                    controls.appendChild(button);
                });
                item.appendChild(controls);
                return item;
            }

            function renderActionEntries(skipEntryList, skipMenuList) {
                var productSelectMode = isProductSelect();
                var optionSelectMode = isOptionSelect();
                updateActionControls(skipMenuList);

                if (actionOptionRootSelect) {
                    clear(actionOptionRootSelect);
                    var rootPrompt = make(doc, 'option', '', rosterRootIds().length ? 'Choose a product in this design…' : 'Add products to this design first');
                    rootPrompt.value = '';
                    actionOptionRootSelect.appendChild(rootPrompt);
                    rosterRootIds().forEach(function (id) {
                        var product = productById(id);
                        var option = make(doc, 'option', '', product ? (product.name || ('#' + id)) : ('Product #' + id));
                        option.value = String(id);
                        actionOptionRootSelect.appendChild(option);
                    });
                    if (optionRootId !== null && rosterRootIds().indexOf(optionRootId) === -1) {
                        // A preserved selection may legitimately point at a root
                        // that is no longer in products[]; it is still shown so
                        // the saved choice is never silently dropped.
                        var preserved = productById(optionRootId);
                        if (preserved) {
                            var kept = make(doc, 'option', '', (preserved.name || ('#' + optionRootId)) + ' (not in this design)');
                            kept.value = String(optionRootId);
                            actionOptionRootSelect.appendChild(kept);
                        }
                    }
                    actionOptionRootSelect.value = optionRootId === null ? '' : String(optionRootId);
                }

                if (isSelectAction()) {
                    // Select Menus render their own per-menu lists. The shared
                    // Buttons list is not part of that view, so it is emptied:
                    // leaving stale Buttons rows in the DOM would keep dead
                    // controls (and their ids) around while Select Menus are
                    // being edited.
                    if (!skipEntryList && actionEntryList) clear(actionEntryList);
                    return;
                }
                if (skipEntryList) return;

                var availableIds = draft.products.filter(function (id) {
                    return productById(id);
                });
                if (actionProductSelect) {
                    clear(actionProductSelect);
                    var promptText = availableIds.length ? 'Choose a product in this design…' : 'Add products to this design first';
                    var prompt = make(doc, 'option', '', promptText);
                    prompt.value = '';
                    actionProductSelect.appendChild(prompt);
                    availableIds.forEach(function (id) {
                        if (actionEntryIndex(id) !== -1) return;
                        var product = productById(id);
                        var option = make(doc, 'option', '', product ? (product.name || ('#' + id)) : ('Product #' + id));
                        option.value = String(id);
                        actionProductSelect.appendChild(option);
                    });
                    var canAdd = draft.action.entries.length < 25 && actionProductSelect.children.length > 1;
                    actionProductSelect.disabled = !canAdd;
                    if (actionAddButton) actionAddButton.disabled = !canAdd;
                }

                clear(actionEntryList);
                draft.action.entries.forEach(function (entry, index) {
                    // The entry element itself is the list child (unchanged from
                    // the pre-existing Buttons contract).
                    actionEntryList.appendChild(renderActionEntry(entry, index));
                });
            }

            function loadOptionFamily(rootId) {
                var sequence = ++optionFamilySequence;
                optionFamily = [];
                renderActionEntries();
                if (rootId === null) return;
                ctx.fetchJSON('/api/shop-publisher/products/' + rootId + '/options').then(function (data) {
                    if (destroyed || ctx.isDestroyed() || sequence !== optionFamilySequence || optionRootId !== rootId) return;
                    if (!data || !data.success || !data.root || data.root.id !== rootId) throw new Error('The selected root family could not be loaded.');
                    optionFamily = Array.isArray(data.options) ? data.options.filter(function (row) {
                        return row && Number(row.option_of_id) === rootId;
                    }) : [];
                    renderActionEntries();
                    if (actionValidationLine) actionValidationLine.textContent = optionFamily.length
                        ? 'Loaded ' + optionFamily.length + ' direct options. Each Select Menu needs at least one choice.'
                        : 'This root has no direct options to select.';
                }).catch(function (error) {
                    if (destroyed || ctx.isDestroyed() || sequence !== optionFamilySequence) return;
                    optionFamily = [];
                    renderActionEntries();
                    if (actionValidationLine) actionValidationLine.textContent = error && error.message ? error.message : 'Could not load this root’s options.';
                });
            }

            function validateActionDraft() {
                var sequence = ++actionValidationSequence;
                var productSelectMode = isProductSelect();
                var optionSelectMode = isOptionSelect();
                var selectMode = productSelectMode || optionSelectMode;
                var minEntries = selectMode ? selectOptionsMinimum() : 1;
                if (optionSelectMode && (optionRootId === null || !isRostered(optionRootId))) {
                    clearPreviewOutput();
                    setDesignCheck('problems');
                    var rootRequired = 'Choose a root product in this design for the Select Menu options source.';
                    if (actionValidationLine) actionValidationLine.textContent = rootRequired;
                    if (previewStatus) previewStatus.textContent = rootRequired;
                    return;
                }
                var counts = actionMenuCounts();
                var minOptions = selectOptionsMinimum();
                var maxOptions = selectOptionsLimit();
                var menuCountInvalid = selectMode && (
                    !counts.length || counts.length > selectMenuLimit() ||
                    counts.some(function (count) { return count < minOptions || count > maxOptions; })
                );
                var buttonEntryInvalid = !selectMode &&
                    (draft.action.entries.length < 1 || draft.action.entries.length > 25);
                if (!draft.products.length || menuCountInvalid || buttonEntryInvalid) {
                    clearPreviewOutput();
                    setDesignCheck('problems');
                    var menuDetails = counts.map(function (count, index) {
                        return 'Menu ' + (index + 1) + ': ' + count;
                    }).join('; ');
                    var incomplete = !draft.products.length
                        ? 'Add root products to Region A and configure an action before previewing.'
                        : (menuCountInvalid
                            ? 'Every Select Menu needs ' + minOptions + '–' + maxOptions +
                                ' choices, with no more than ' + selectMenuLimit() +
                                ' menus. ' + menuDetails + '.'
                            : (optionSelectMode
                                ? 'Add at least ' + minEntries + ' direct option of the selected root before previewing.'
                                : (productSelectMode
                                    ? 'Add at least ' + minEntries + ' product in this design as a Select Menu choice before previewing.'
                                    : 'Add at least one product in this design as a button before previewing.')));
                    if (actionValidationLine) actionValidationLine.textContent = incomplete;
                    if (previewStatus) previewStatus.textContent = incomplete;
                    return;
                }
                setDesignCheck('checking');
                if (actionValidationLine) actionValidationLine.textContent = 'Resolving complete design through the existing Shop pipeline…';
                if (previewStatus) previewStatus.textContent = 'Loading complete-design preview…';
                clearPreviewOutput();
                var configuredMenus = hasMenuLayout();
                var action = {
                    kind: draft.action.kind,
                    entries: draft.action.entries.map(function (entry) {
                        var built = { product_id: entry.product_id, label: entry.label || '', emoji: entry.emoji || '' };
                        if (selectMode) built.description = entry.description || '';
                        if (configuredMenus) built.menu_index = actionMenuIndex(entry);
                        // Inline pricing must travel WITH the preview request,
                        // otherwise the resolver never sees it and the Preview
                        // shows a label without the price that publication will
                        // add. Sent only for Select choices that opted in, only
                        // as a real boolean, so every other design keeps its
                        // exact previous payload.
                        if (selectMode && entry.price_in_label === true) built.price_in_label = true;
                        return built;
                    }),
                };
                if (Object.prototype.hasOwnProperty.call(draft.action, 'require_confirmation')) {
                    action.require_confirmation = draft.action.require_confirmation === true;
                }
                if (configuredMenus) {
                    action.menus = draft.action.menus.map(function (menu) {
                        return { placeholder: String(menu && menu.placeholder || '') };
                    });
                } else if (selectMode) {
                    action.placeholder = draft.action.placeholder || '';
                }
                requestJSON(PREVIEW_URL, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        // Saved Designs get stable component IDs in both Preview
                        // and publication. Unsaved drafts use the same zero
                        // context as the server's existing preview default.
                        id: currentDesignId == null ? 0 : currentDesignId,
                        presentation: {
                            mode: draft.presentation.mode,
                            content: draft.presentation.content,
                            embeds: draft.presentation.embeds,
                        },
                        products: draft.products.slice(),
                        action: action,
                    }),
                }).then(function (data) {
                    if (destroyed || ctx.isDestroyed() || sequence !== actionValidationSequence) return;
                    if (!data || !data.success || !data.preview) {
                        var message = data && data.error ? data.error : 'Complete-design preview failed.';
                        if (data && data.problems && data.problems.length) message = data.problems[0].message || message;
                        clearPreviewOutput();
                        setDesignCheck('problems');
                        if (actionValidationLine) actionValidationLine.textContent = message;
                        if (previewStatus) previewStatus.textContent = message;
                        return;
                    }
                    // Remember the authoritative labels for the inline-price
                    // preview line BEFORE rendering, then refresh the choice
                    // rows so the note reflects this resolution instead of the
                    // placeholder it was rendered with. The key is
                    // "<product_id>:<request entry index>", which is stable
                    // because the resolver preserves entry order.
                    lastResolvedLabels = {};
                    ((data.preview.action || {}).entries || []).forEach(function (resolvedEntry, resolvedIndex) {
                        if (!resolvedEntry) return;
                        lastResolvedLabels[String(resolvedEntry.product_id) + ':' + String(resolvedIndex)] =
                            typeof resolvedEntry.label === 'string' ? resolvedEntry.label : '';
                    });
                    renderCompletePreview(data.preview);
                    renderActionEntries();
                    var built = data.preview.action || {};
                    var entries = built.entries || [];
                    var warnings = data.preview.warnings || [];
                    var kindLabel = selectMode ? 'Select Menu choice' : 'green button';
                    setDesignCheck(warnings.length ? 'warnings' : 'valid');
                    if (actionValidationLine) {
                        actionValidationLine.textContent = warnings.length
                            ? 'Built ' + entries.length + ' ' + kindLabel + (entries.length === 1 ? '' : 's') + ' with ' + warnings.length + ' warning(s): ' + (warnings[0].message || 'review the Shop validation warnings.')
                            : 'Valid — the existing builder produced ' + entries.length + ' ' + kindLabel + (entries.length === 1 ? '' : 's') + '.';
                    }
                    if (previewStatus) previewStatus.textContent = 'Preview ready' + (warnings.length ? ' · ' + warnings.length + ' warning(s)' : ' · no warnings');
                }).catch(function (error) {
                    if (destroyed || ctx.isDestroyed() || sequence !== actionValidationSequence) return;
                    clearPreviewOutput();
                    // A structured 4xx body is the server describing blocking
                    // problems; transport failures, 5xx, and unreadable bodies
                    // are request/connection errors.
                    var structuredRejection = !!(error && error.data && error.status >= 400 && error.status < 500);
                    setDesignCheck(structuredRejection ? 'problems' : 'error');
                    var message = error && error.message ? error.message : 'Complete-design preview request failed.';
                    if (actionValidationLine) actionValidationLine.textContent = message;
                    if (previewStatus) previewStatus.textContent = message;
                });
            }

            // Add button for the Buttons action only; Select Menus add their
            // choices through their own per-menu Add choice control.
            function addActionEntry() {
                if (isSelectAction()) return;
                if (!actionProductSelect) return;
                var rawId = actionProductSelect.value;
                var id = parseInt(rawId, 10);
                if (!rawId || !isFinite(id) || actionEntryIndex(id) !== -1) return;
                if (draft.action.entries.length >= 25) return;
                if (!isRostered(id) || !productById(id)) return;
                draft.action.entries.push({ product_id: id, label: '', emoji: '' });
                renderActionEntries();
                showActionContext(draft.action.entries.length - 1);
                invalidatePreview();
                if (actionValidationLine) actionValidationLine.textContent = 'Button added.';
            }

            // D4: the Mode selector carries a live description of what the member
            // will actually receive in Discord for the selected presentation mode.
            function updateModeHint() {
                if (!modeHint) return;
                modeHint.textContent = (modeSelect && modeSelect.value === 'frame')
                    ? 'Shop banner (static): a shared static presentation without product-specific tokens. Products appear only in the purchase buttons or menus.'
                    : 'Product cards (one Discord message): product-specific embeds are repeated within one Discord message. Product tokens resolve per product inside the embeds.';
            }

            function syncPresentation() {
                var payload = model.toDiscordPayload(editorStore.getDocument());
                var nextContent = payload.content || '';
                var nextEmbeds = payload.embeds || [];
                var nextMode = modeSelect.value === 'frame' ? 'frame' : 'per_product';
                var changed = draft.presentation.content !== nextContent ||
                    draft.presentation.mode !== nextMode ||
                    JSON.stringify(draft.presentation.embeds) !== JSON.stringify(nextEmbeds);
                // Keep the required keys even when the canonical wire payload
                // omits empty content or filters an empty placeholder embed.
                draft.presentation.content = nextContent;
                draft.presentation.embeds = nextEmbeds;
                draft.presentation.mode = nextMode;
                if (changed) invalidatePreview();
            }

            function validateDocument(document_) {
                if (!validator || !validator.validate) return [];
                return validator.validate(document_, limits);
            }

            if (model && storeModule && views && views.rail && views.inspector) {
                var initial = model.fromApiDocument('', [], {});
                editorStore = storeModule.createStore({ document: model.normalizeDocument(initial), reducers: storeModule.createReducers(model) });
                rail = views.rail.create({ document: doc, store: editorStore, mount: railMount, limits: limits, label: 'Presentation embeds' });
                inspector = views.inspector.create({ document: doc, store: editorStore, mount: inspectorMount, model: model, limits: limits });
                function applyDocument(document_) {
                    editorStore.dispatch({ type: 'document/load', document: model.normalizeDocument(document_), meta: { history: false } });
                    editorStore.dispatch({ type: 'ui/selectNode', nodeId: 'content' });
                    syncPresentation();
                    var issues = validateDocument(editorStore.getDocument());
                    editorStore.dispatch({ type: 'ui/setIssues', issues: issues });
                    if (validationLine) validationLine.textContent = issues.length ? issues.length + ' validation issue(s); review the selected fields.' : 'Presentation is valid under the current Discord limits.';
                }
                applyPresentationDocument = applyDocument;
                unsubscribeDocument = editorStore.subscribe(function (state) { return state.document; }, function (document_) {
                    syncPresentation();
                    var issues = validateDocument(document_);
                    editorStore.dispatch({ type: 'ui/setIssues', issues: issues });
                    if (validationLine) validationLine.textContent = issues.length ? issues.length + ' validation issue(s); review the selected fields.' : 'Presentation is valid under the current Discord limits.';
                });
                applyDocument(initial);
                ctx.on(modeSelect, 'change', function () { updateModeHint(); syncPresentation(); });
                ctx.on(templateSelect, 'change', function () {
                    var name = templateSelect.value; var seq = ++loadSequence;
                    if (!name) {
                        draftSourceName = '';
                        editRevision += 1;
                        applyDocument(model.fromApiDocument('', [], {}));
                        draft.presentation.mode = modeSelect.value || 'per_product';
                        refreshDirtyState();
                        setStatus('Blank presentation selected.');
                        return;
                    }
                    ctx.fetchJSON(TEMPLATE_URL + encodeURIComponent(name)).then(function (data) {
                        if (destroyed || ctx.isDestroyed() || seq !== loadSequence) return;
                        var template = data && data.template;
                        if (!template) { setStatus('Template could not be loaded.', true); return; }
                        // The existing template read route returns content/embeds.
                        var source = template.embeds !== undefined || template.content !== undefined ? template : { content: '', embeds: [template] };
                        draftSourceName = name;
                        editRevision += 1;
                        applyDocument(model.normalizeDocument(model.fromApiDocument(source.content, source.embeds, {})));
                        syncPresentation();
                        refreshDirtyState();
                        setStatus('Template loaded into the in-memory presentation.');
                    }).catch(function (error) { if (!destroyed && !ctx.isDestroyed() && seq === loadSequence) setStatus('Template could not be loaded: ' + (error.message || 'network error'), true); });
                });
            } else if (validationLine) {
                validationLine.textContent = 'Embed editor modules did not load.';
            }

            ctx.on(categorySelect, 'change', function () { categoryFilter = categorySelect.value || ''; renderAvailable(); });
            // M4: category management controls (create/update/delete + per-product assignment).
            resetCategoryForm(); // deterministic create-mode defaults in every DOM
            if (categorySaveButton) ctx.on(categorySaveButton, 'click', function () { saveCategory(); });
            if (categoryCancelButton) ctx.on(categoryCancelButton, 'click', function () {
                resetCategoryForm();
                setCategoryStatus('Edit cancelled.', false);
            });
            if (categoryList) ctx.on(categoryList, 'click', function (event) {
                var button = event.target;
                if (!button || !button.getAttribute) return;
                var editId = button.getAttribute('data-category-edit');
                if (editId !== null && editId !== undefined && !button.disabled) {
                    editCategory(parseInt(editId, 10));
                    return;
                }
                var deleteId = button.getAttribute('data-category-delete');
                if (deleteId !== null && deleteId !== undefined && !button.disabled) {
                    deleteCategory(parseInt(deleteId, 10));
                }
            });
            ctx.on(available, 'change', function (event) {
                var select = event.target;
                if (!select || !select.getAttribute || select.getAttribute('data-product-category') === null) return;
                var productId = parseInt(select.getAttribute('data-product-category'), 10);
                if (!isFinite(productId)) return;
                var raw = select.value;
                if (raw === '') { assignProductCategory(productId, null); return; }
                var categoryId = parseInt(raw, 10);
                if (!isFinite(categoryId)) return;
                assignProductCategory(productId, categoryId);
            });
            ctx.on(available, 'click', function (event) {
                var button = event.target; if (!button || !button.getAttribute) return;
                var rawId = button.getAttribute('data-add-product');
                if (rawId === null || rawId === undefined) {
                    var availableRowId = rowIdFromTarget(button, available, 'data-available-id');
                    if (availableRowId !== null && productById(availableRowId)) showProductContext(availableRowId);
                    return;
                }
                if (button.disabled) return;
                var id = parseInt(rawId, 10); var product = productById(id);
                if (!isFinite(id) || isRostered(id) || !isRootProduct(product)) return;
                draft.products.push(id);
                markAvailableProductAdded(id, button);
                renderRoster();
                renderActionEntries();
                showProductContext(id);
                invalidatePreview();
                setStatus('Added ' + (product.name || ('product ' + id)) + ' to the root roster.');
            });
            ctx.on(rosterList, 'click', function (event) {
                var button = event.target; if (!button || !button.getAttribute) return;
                var action = button.getAttribute('data-roster-action'); var id = parseInt(button.getAttribute('data-product-id'), 10); var index = draft.products.indexOf(id);
                if (!action) {
                    var rosterRowId = rowIdFromTarget(button, rosterList, 'data-roster-id');
                    if (rosterRowId !== null) showProductContext(rosterRowId);
                    return;
                }
                if (index < 0) return;
                if (action === 'up' || action === 'down') {
                    var targetIndex = action === 'up' ? index - 1 : index + 1;
                    if (targetIndex < 0 || targetIndex >= draft.products.length) return;
                    var row = null;
                    for (var rowIndex = 0; rowIndex < rosterList.children.length; rowIndex += 1) {
                        if (Number(rosterList.children[rowIndex].getAttribute('data-roster-id')) === id) {
                            row = rosterList.children[rowIndex];
                            break;
                        }
                    }
                    if (!row) return;
                    var viewState = captureViewState(button);
                    var hadFocus = row.contains(activeElement());
                    var adjacent = draft.products[targetIndex];
                    draft.products[targetIndex] = draft.products[index];
                    draft.products[index] = adjacent;
                    moveListChild(rosterList, row, targetIndex);
                    refreshRosterOrderDom();
                    var selectedRootChoice = actionOptionRootSelect && actionOptionRootSelect.value;
                    var selectedActionProduct = actionProductSelect && actionProductSelect.value;
                    renderActionEntries(true, true);
                    if (actionOptionRootSelect && selectedRootChoice !== undefined) actionOptionRootSelect.value = selectedRootChoice;
                    if (actionProductSelect && selectedActionProduct !== undefined) actionProductSelect.value = selectedActionProduct;
                    showProductContext(id);
                    invalidatePreview();
                    setStatus('Product roster updated.');
                    restoreViewState(viewState, hadFocus ? preferredRowControl(row, 'data-roster-action', action) : null);
                    return;
                }
                if (action !== 'remove') return;
                draft.products.splice(index, 1);
                renderCatalog(); showProductContext(id); invalidatePreview(); setStatus('Product roster updated.');
            });
            renderActionEntries();
            // Changing the action kind or the choice source REPLACES every
            // configured choice (choices belong to a source: product ids,
            // option ids of one product, or buttons). That is destructive, so
            // it always asks first and names the exact number of choices at
            // risk. Declining restores the selectors and leaves the draft —
            // and auto-save — completely untouched.
            function applyActionKindFromUi() {
                var previousKind = draft.action.kind;
                var nextKind = storedKindFromUi();
                var affected = (draft.action.entries || []).length;
                var destructive = previousKind !== nextKind &&
                    (previousKind === 'option_select' || nextKind === 'option_select');
                if (destructive && affected > 0) {
                    var choiceWord = affected === 1 ? 'choice' : 'choices';
                    var confirmed = confirmAction('Changing this replaces the ' + affected + ' configured ' +
                        choiceWord + ' in this design.\n\nThe ' + choiceWord + ' will be removed and cannot be ' +
                        'restored unless you reload the saved design without saving.\n\nRemove ' +
                        affected + ' ' + choiceWord + ' and continue?');
                    if (!confirmed) {
                        syncActionSelectorsFromDraft();
                        if (actionValidationLine) actionValidationLine.textContent =
                            'Change cancelled — the ' + affected + ' ' + choiceWord + ' are still here.';
                        setStatus('Change cancelled. Nothing was removed.');
                        return;
                    }
                }
                if (destructive) {
                    draft.action.entries = [];
                    actionMenuTargetIndex = 0;
                    optionFamilySequence += 1;
                    optionFamily = [];
                }
                draft.action.kind = nextKind;
                if (!isOptionSelect()) {
                    optionRootId = null;
                    lastMenuOptionSource = null;
                    menuOptionSource = null;
                    menuOptionSourceSequence += 1;
                }
                syncMenuSourcesFromRoot();
                // Choices carried over from another kind do not name a menu yet;
                // every choice in a Select Menu must belong to one.
                if (isSelectAction()) {
                    var carryCounts = actionMenuCounts();
                    (draft.action.entries || []).forEach(function (entry) {
                        if (!isFinite(Number(entry.menu_index))) {
                            var room = 0;
                            for (var i = 0; i < carryCounts.length; i += 1) {
                                if (carryCounts[i] < selectOptionsLimit()) { room = i; break; }
                            }
                            entry.menu_index = room;
                            carryCounts[room] += 1;
                        }
                    });
                }
                renderActionEntries();
                refreshMenuOptionSource();
                selectedInspectorContext = { type: 'action-kind', kind: nextKind };
                setContextInspector('Purchase action', ['Action kind: ' + actionKindDisplay(nextKind), 'Edit choices in the center workspace.']);
                invalidatePreview();
                var removedNote = destructive && affected
                    ? ' Removed ' + affected + ' previous ' + (affected === 1 ? 'choice' : 'choices') + '.'
                    : '';
                if (actionValidationLine) actionValidationLine.textContent = (isOptionSelect()
                    ? 'Choose the product whose options you are offering, then add the options to each Select Menu.'
                    : (isProductSelect()
                        ? 'Every Select Menu needs at least one choice from the products in this design.'
                        : 'Buttons need at least one product in this design.')) + removedNote;
            }

            // Put the kind/source selectors back in sync with the draft after a
            // declined destructive change, without touching the draft itself.
            function syncActionSelectorsFromDraft() {
                if (actionKindSelect) actionKindSelect.value = draft.action.kind === 'buttons' ? 'buttons' : 'select_menu';
                if (actionSourceSelect) actionSourceSelect.value = isOptionSelect() ? 'options' : 'products';
                renderActionEntries();
            }
            ctx.on(actionKindSelect, 'change', applyActionKindFromUi);
            ctx.on(actionSourceSelect, 'change', applyActionKindFromUi);
            ctx.on(actionRequireConfirmation, 'change', function () {
                draft.action.require_confirmation = !!actionRequireConfirmation.checked;
                invalidatePreview();
                if (actionValidationLine) {
                    actionValidationLine.textContent = draft.action.require_confirmation
                        ? 'Members will confirm this purchase privately before anything is charged.'
                        : 'Purchases from this design will continue without an extra confirmation.';
                }
            });
            ctx.on(actionOptionRootSelect, 'change', function () {
                var rawRootId = actionOptionRootSelect.value;
                var selectedRoot = rawRootId ? parseInt(rawRootId, 10) : NaN;
                if (rawRootId && (!isFinite(selectedRoot) || rosterRootIds().indexOf(selectedRoot) === -1)) return;
                var nextRootId = rawRootId ? selectedRoot : null;
                if (nextRootId === optionRootId) return;
                // Choice ids belong to one product's options. Switching to a
                // different product therefore replaces them — ask first and
                // name how many choices would be lost.
                var affected = (draft.action.entries || []).length;
                if (affected > 0 && nextRootId !== null) {
                    var choiceWord = affected === 1 ? 'choice' : 'choices';
                    var confirmed = confirmAction('Switching to the options of another product replaces the ' +
                        affected + ' configured ' + choiceWord + ' in this design.\n\nRemove ' + affected +
                        ' ' + choiceWord + ' and continue?');
                    if (!confirmed) {
                        actionOptionRootSelect.value = optionRootId === null ? '' : String(optionRootId);
                        if (actionValidationLine) actionValidationLine.textContent =
                            'Product unchanged — the ' + affected + ' ' + choiceWord + ' are still here.';
                        setStatus('Product change cancelled. Nothing was removed.');
                        return;
                    }
                }
                optionRootId = nextRootId;
                if (optionRootId !== null) showProductContext(optionRootId);
                draft.action.entries = [];
                actionMenuTargetIndex = 0;
                optionFamily = [];
                lastMenuOptionSource = null;
                menuOptionSource = null;
                menuOptionSourceSequence += 1;
                syncMenuSourcesFromRoot();
                renderActionEntries();
                invalidatePreview();
                loadOptionFamily(optionRootId);
                refreshMenuOptionSource();
                if (actionValidationLine && optionRootId === null) actionValidationLine.textContent = 'Choose the product whose options you are offering.';
            });
            ctx.on(actionMenuSettingsList, 'input', function (event) {
                var input = event.target;
                if (!input || !input.getAttribute || input.getAttribute('data-menu-field') !== 'placeholder') return;
                var index = Number(input.getAttribute('data-menu-index'));
                if (!isSelectAction() || !isFinite(index) || Math.floor(index) !== index || index < 0) return;
                if (hasMenuLayout()) {
                    if (!draft.action.menus[index]) return;
                    draft.action.menus[index].placeholder = input.value;
                } else if (index === 0) {
                    draft.action.placeholder = input.value;
                } else return;
                invalidatePreview();
                if (actionValidationLine) actionValidationLine.textContent =
                    'Select Menu ' + (index + 1) + ' placeholder changed.';
            });
            ctx.on(actionMenuSettingsList, 'click', function (event) {
                var button = event.target;
                if (!button || !button.getAttribute) return;
                // Per-menu Add choice / Add all remaining. The button names its
                // own menu, so no global target selector is involved.
                var addIndex = button.getAttribute('data-menu-add-choice');
                if (addIndex !== null && addIndex !== undefined && !button.disabled) {
                    var menuIndex = Number(addIndex);
                    if (!isFinite(menuIndex) || Math.floor(menuIndex) !== menuIndex) return;
                    var menuItem = actionMenuSettingsList.children[menuIndex];
                    var picker = menuItem && menuItem.querySelector('[data-menu-product="' + menuIndex + '"]');
                    addMenuChoice(menuIndex, picker);
                    return;
                }
                var addAllIndex = button.getAttribute('data-menu-add-all');
                if (addAllIndex !== null && addAllIndex !== undefined && !button.disabled) {
                    addAllMenuChoices(Number(addAllIndex));
                    return;
                }
                var operation = button.getAttribute('data-menu-operation');
                var index = Number(button.getAttribute('data-menu-index'));
                if (!operation || !isFinite(index) || Math.floor(index) !== index) return;
                if (operation === 'up') reorderSelectMenu(index, -1, button);
                else if (operation === 'down') reorderSelectMenu(index, 1, button);
                else if (operation === 'remove') removeSelectMenu(index);
            });
            // Collapsing a choice is view state only; remember it so a
            // re-render (add, reorder, preview) keeps the same rows folded.
            ctx.on(actionMenuSettingsList, 'toggle', function (event) {
                var target = event && event.target;
                if (!target || !target.getAttribute) return;
                var productId = target.getAttribute('data-choice-product-id');
                if (productId === null || productId === undefined) return;
                expandedChoices[String(productId)] = target.hasAttribute
                    ? target.hasAttribute('open') : !!target.open;
            }, true);
            ctx.on(actionAddMenuButton, 'click', addSelectMenu);
            ctx.on(actionAddButton, 'click', addActionEntry);
            // M3 workflow (non-forced progression): Products → Presentation →
            // Purchase Action → Preview → Publish. This is the only guided
            // jump; every section stays freely reachable at any time and the
            // draft is never touched by navigation.
            if (continuePresentation) ctx.on(continuePresentation, 'click', function () {
                var target = root.querySelector('#sd-presentation');
                if (!target) return;
                root.setAttribute('data-workflow-stage', 'presentation');
                if (typeof target.scrollIntoView === 'function') {
                    try { target.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch (_e) {
                        try { target.scrollIntoView(); } catch (_e2) { /* non-browser embedders */ }
                    }
                }
                if (statusLine) statusLine.textContent = 'Continue with Presentation — build the message members will see.';
            });
            // Select Menu choices live inside their own menu groups, Buttons in
            // the shared list, so the SAME delegated editors serve both
            // containers. `container` is the list the event was delegated on.
            function onActionEntryInput(container, event) {
                var input = event.target;
                if (!input || !input.getAttribute) return;
                var field = input.getAttribute('data-action-field');
                var isPriceToggle = field === 'price_in_label';
                if (field !== 'label' && field !== 'description' && field !== 'emoji' && !isPriceToggle) return;
                var parent = input.parentNode;
                while (parent && parent !== container && !parent.hasAttribute('data-action-entry')) parent = parent.parentNode;
                if (!parent || parent === container) return;
                var index = parseInt(parent.getAttribute('data-action-entry'), 10);
                if (!isFinite(index) || !draft.action.entries[index]) return;
                if (isPriceToggle) {
                    // Stored only as a real boolean; unchecking removes the key
                    // so a design that never used inline pricing stays exactly
                    // as it was.
                    if (input.checked === true) draft.action.entries[index].price_in_label = true;
                    else delete draft.action.entries[index].price_in_label;
                } else {
                    draft.action.entries[index][field] = input.value;
                }
                showActionContext(index);
                invalidatePreview();
                if (actionValidationLine) actionValidationLine.textContent = isOptionSelect()
                    ? (isPriceToggle
                        ? (input.checked === true
                            ? 'Price will be shown in this choice’s label. The price comes from the product and the description is unchanged.'
                            : 'Price removed from this choice’s label.')
                        : 'Select Menu configuration changed.')
                    : (isProductSelect()
                        ? 'Select Menu configuration changed.'
                        : 'Button configuration changed.');
                if (isPriceToggle) renderActionEntries();
            }
            ctx.on(actionEntryList, 'input', function (event) { onActionEntryInput(actionEntryList, event); });
            ctx.on(actionMenuSettingsList, 'input', function (event) {
                // A menu's placeholder field is handled by the settings handler;
                // anything carrying data-action-field is a choice field.
                if (!event.target || !event.target.getAttribute) return;
                if (event.target.getAttribute('data-menu-field')) return;
                onActionEntryInput(actionMenuSettingsList, event);
            });
            function onActionEntryMenuChange(container, event) {
                var select = event.target;
                if (!select || !select.getAttribute || select.getAttribute('data-action-field') !== 'menu_index' || !hasMenuLayout()) return;
                var parent = select.parentNode;
                while (parent && parent !== container && !parent.hasAttribute('data-action-entry')) parent = parent.parentNode;
                if (!parent || parent === container) return;
                var index = parseInt(parent.getAttribute('data-action-entry'), 10);
                var menuIndex = Number(select.value);
                var counts = actionMenuCounts();
                if (!isFinite(index) || !draft.action.entries[index] || !isFinite(menuIndex) ||
                        Math.floor(menuIndex) !== menuIndex || menuIndex < 0 || menuIndex >= counts.length) return;
                var previousMenu = actionMenuIndex(draft.action.entries[index]);
                if (menuIndex !== previousMenu && counts[menuIndex] >= selectOptionsLimit()) return;
                draft.action.entries[index].menu_index = menuIndex;
                actionMenuTargetIndex = menuIndex;
                renderActionEntries();
                showActionContext(index);
                invalidatePreview();
                if (actionValidationLine) actionValidationLine.textContent =
                    'Choice moved to Select Menu ' + (menuIndex + 1) + '.';
            }
            function onActionEntryClick(container, event) {
                var button = event.target;
                if (!button || !button.getAttribute) return;
                var entryNode = button;
                while (entryNode && entryNode !== container && !entryNode.hasAttribute('data-action-entry')) entryNode = entryNode.parentNode;
                if (entryNode && entryNode !== container) showActionContext(parseInt(entryNode.getAttribute('data-action-entry'), 10));
                if (button.getAttribute('data-menu-add-choice') !== null ||
                        button.getAttribute('data-menu-add-all') !== null ||
                        button.getAttribute('data-menu-operation') !== null) {
                    // The per-menu Add/Add all/order buttons have their own
                    // handler; they are not choice-row operations.
                    return;
                }
                var operation = button.getAttribute('data-action-operation');
                var index = parseInt(button.getAttribute('data-action-index'), 10);
                if (!operation || !isFinite(index) || !draft.action.entries[index]) return;
                if (operation === 'up' || operation === 'down') {
                    var targetIndex = operation === 'up' ? index - 1 : index + 1;
                    if (targetIndex < 0 || targetIndex >= draft.action.entries.length || !entryNode || entryNode === container) return;
                    if (container !== actionEntryList) {
                        // Per-menu lists hold only ONE menu's choices, so their
                        // rows are not contiguous in action.entries: swap the
                        // two entries and re-render instead of moving DOM nodes.
                        var neighbour = draft.action.entries[targetIndex];
                        if (actionMenuIndex(neighbour) !== actionMenuIndex(entryNode
                                ? draft.action.entries[index] : neighbour)) return;
                        draft.action.entries[targetIndex] = draft.action.entries[index];
                        draft.action.entries[index] = neighbour;
                        renderActionEntries();
                        showActionContext(targetIndex);
                        invalidatePreview();
                        if (actionValidationLine) actionValidationLine.textContent = 'Choice order changed.';
                        return;
                    }
                    var viewState = captureViewState(button);
                    var hadFocus = entryNode.contains(activeElement());
                    var adjacent = draft.action.entries[targetIndex];
                    draft.action.entries[targetIndex] = draft.action.entries[index];
                    draft.action.entries[index] = adjacent;
                    moveListChild(container, entryNode, targetIndex);
                    refreshActionEntryOrderDom();
                    showActionContext(targetIndex);
                    invalidatePreview();
                    if (actionValidationLine) actionValidationLine.textContent = isSelectAction()
                        ? 'Select entry order changed.'
                        : 'Button order changed.';
                    restoreViewState(viewState, hadFocus ? preferredRowControl(entryNode, 'data-action-operation', operation) : null);
                    return;
                }
                if (operation !== 'remove') return;
                draft.action.entries.splice(index, 1);
                renderActionEntries();
                if (draft.action.entries[index]) showActionContext(index);
                else if (draft.action.entries.length) showActionContext(draft.action.entries.length - 1);
                else setContextInspector('Purchase action', ['Action kind: ' + actionKindDisplay(draft.action.kind), 'No action entries configured.']);
                invalidatePreview();
                if (actionValidationLine) actionValidationLine.textContent = isSelectAction()
                    ? 'Select entry order changed.'
                    : 'Button order changed.';
            }
            ctx.on(actionEntryList, 'click', function (event) { onActionEntryClick(actionEntryList, event); });
            // Select Menu choice rows carry the identical data-action-operation
            // controls, so the same editors run for the per-menu lists.
            ctx.on(actionMenuSettingsList, 'click', function (event) {
                onActionEntryClick(actionMenuSettingsList, event);
            });
            ctx.on(actionEntryList, 'change', function (event) { onActionEntryMenuChange(actionEntryList, event); });
            ctx.on(actionMenuSettingsList, 'change', function (event) { onActionEntryMenuChange(actionMenuSettingsList, event); });

            // The selected product for an option-based design is restored from
            // THREE places, most explicit first, so a product with ZERO child
            // options keeps its selection across save and reload:
            //   1. the per-menu source persisted with each Select Menu,
            //   2. the option_of_id of any saved choice (legacy designs),
            //   3. nothing — the design simply has no selection yet.
            function inferOptionRoot(action) {
                if (!action || action.kind !== 'option_select') return null;
                var menus = Array.isArray(action.menus) ? action.menus : [];
                for (var m = 0; m < menus.length; m += 1) {
                    var source = menuSourceOf(menus[m]);
                    if (source.type === 'options') return source.rootId;
                }
                var entries = Array.isArray(action.entries) ? action.entries : [];
                var rootId = null;
                for (var i = 0; i < entries.length; i += 1) {
                    var option = productById(Number(entries[i].product_id));
                    if (!option || option.option_of_id == null) return null;
                    var candidate = Number(option.option_of_id);
                    if (rootId !== null && rootId !== candidate) return null;
                    rootId = candidate;
                }
                return rootId !== null && rosterRootIds().indexOf(rootId) !== -1 ? rootId : null;
            }

            function restoreSavedDesign(record) {
                if (!record || !record.design || !Array.isArray(record.design.products) || !record.design.presentation || !record.design.action) {
                    setDesignStatus('This saved design does not contain a complete supported design snapshot.', true);
                    return false;
                }
                for (var rosterIndex = 0; rosterIndex < record.design.products.length; rosterIndex += 1) {
                    var rosterProduct = productById(Number(record.design.products[rosterIndex]));
                    if (rosterProduct && !isRootProduct(rosterProduct)) {
                        setDesignStatus('This saved design contains an option in products[]. Only root products may be rostered.', true);
                        return false;
                    }
                }
                suppressDirty = true;
                editRevision += 1;
                draftGeneration += 1;
                draftSourceName = record.source_template_name || '';
                draft.products = record.design.products.slice();
                draft.action = cloneJson(record.design.action);
                if (!Array.isArray(draft.action.entries)) draft.action.entries = [];
                if (!draft.action.kind) draft.action.kind = 'buttons';
                if (Object.prototype.hasOwnProperty.call(draft.action, 'menus')) {
                    if ((draft.action.kind !== 'product_select' && draft.action.kind !== 'option_select') ||
                            !Array.isArray(draft.action.menus) || draft.action.menus.length < 1 ||
                            draft.action.menus.length > selectMenuLimit() ||
                            !draft.action.menus.every(function (menu) { return menu && typeof menu === 'object' && !Array.isArray(menu); })) {
                        suppressDirty = false;
                        setDesignStatus('This saved design has an unsupported Select Menu configuration.', true);
                        return false;
                    }
                    draft.action.menus = draft.action.menus.map(function (menu, index) {
                        var restored = { placeholder: String(menu.placeholder || ('Select Menu ' + (index + 1) + '…')) };
                        if (Number.isInteger(menu.option_of_id) && menu.option_of_id > 0) {
                            restored.option_of_id = menu.option_of_id;
                        }
                        return restored;
                    });
                    draft.action.entries.forEach(function (entry) {
                        if (!entry || typeof entry !== 'object') return;
                        var menuIndex = Number(entry.menu_index);
                        if (!isFinite(menuIndex) || Math.floor(menuIndex) !== menuIndex ||
                                menuIndex < 0 || menuIndex >= draft.action.menus.length) menuIndex = 0;
                        entry.menu_index = menuIndex;
                    });
                    actionMenuTargetIndex = suggestedActionMenuIndex();
                    if (actionMenuTargetIndex < 0) actionMenuTargetIndex = 0;
                } else {
                    draft.action.entries.forEach(function (entry) {
                        if (entry && Object.prototype.hasOwnProperty.call(entry, 'menu_index')) delete entry.menu_index;
                    });
                    actionMenuTargetIndex = 0;
                }
                draft.presentation = cloneJson(record.design.presentation);
                modeSelect.value = draft.presentation.mode === 'frame' ? 'frame' : 'per_product';
                if (designNameInput) designNameInput.value = record.name || '';
                if (templateSelect) templateSelect.value = draftSourceName;
                optionFamilySequence += 1;
                optionFamily = [];
                lastMenuOptionSource = null;
                menuOptionSource = null;
                menuOptionSourceSequence += 1;
                optionRootId = inferOptionRoot(draft.action);
                if (applyPresentationDocument && model) {
                    applyPresentationDocument(model.fromApiDocument(
                        draft.presentation.content || '',
                        draft.presentation.embeds || [],
                        {}
                    ));
                }
                renderCatalog();
                setSavedBaseline(record);
                setDesignSelection(String(record.id));
                suppressDirty = false;
                refreshDirtyState();
                clearPreviewOutput();
                invalidatePreview('Loaded saved design.');
                if (optionRootId !== null) loadOptionFamily(optionRootId);
                else if (draft.action.kind === 'option_select' && draft.action.entries.length && actionValidationLine) {
                    actionValidationLine.textContent = 'These choices are kept, but the product they belong to is no longer in this design. Add that product back, or choose the product again.';
                }
                refreshMenuOptionSource();
                if (draft.products.length) showProductContext(draft.products[0]);
                else if (draft.action.entries.length) showActionContext(0);
                else setContextInspector('Design loaded', ['Configure products and actions in the center workspace.']);
                updateDesignControls();
                return true;
            }

            function resetToNewDesign() {
                suppressDirty = true;
                editRevision += 1;
                draftGeneration += 1;
                draft.products = [];
                draft.presentation = { mode: 'per_product', content: '', embeds: [] };
                draft.action = { kind: 'buttons', entries: [] };
                draftSourceName = '';
                currentDesignId = null;
                baselineSnapshot = null;
                optionRootId = null;
                optionFamily = [];
                actionMenuTargetIndex = 0;
                optionFamilySequence += 1;
                lastMenuOptionSource = null;
                menuOptionSource = null;
                menuOptionSourceSequence += 1;
                expandedChoices = Object.create(null);
                if (designNameInput) designNameInput.value = '';
                if (templateSelect) templateSelect.value = '';
                if (modeSelect) modeSelect.value = 'per_product';
                if (applyPresentationDocument && model) applyPresentationDocument(model.fromApiDocument('', [], {}));
                renderCatalog();
                suppressDirty = false;
                refreshDirtyState();
                invalidatePreview('New design. Configure products and an action to begin.');
                setContextInspector('New design', ['Configure products and actions in the center workspace.']);
                updateDesignControls();
            }

            function selectedSavedDesign() {
                if (!designSelect) return null;
                var id = parseInt(designSelect.value, 10);
                for (var i = 0; i < savedDesigns.length; i += 1) if (Number(savedDesigns[i].id) === id) return savedDesigns[i];
                return null;
            }

            ctx.on(designSelect, 'change', updateDesignControls);
            ctx.on(designNameInput, 'input', function () {
                editRevision += 1;
                refreshDirtyState();
            });
            ctx.on(designSaveButton, 'click', function () {
                if (!designNameInput || !String(designNameInput.value || '').trim()) {
                    setDesignStatus('Enter a design name before saving.', true);
                    return;
                }
                if (createInFlight) {
                    setDesignStatus('The first save is still running. Try again in a moment.');
                    return;
                }
                if (designSaveButton) designSaveButton.disabled = true;
                setDesignStatus(currentDesignId == null ? 'Creating saved design…' : 'Saving full design changes…');
                var revision = editRevision;
                var body = currentDesignSnapshot();
                if (currentDesignId !== null) body.id = currentDesignId;
                var requestSequence = ++saveRequestSequence;
                var generation = draftGeneration;
                var creating = body.id == null;
                if (creating) createInFlight = true;
                requestJSON(DESIGNS_URL, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                }).then(function (data) {
                    if (creating) createInFlight = false;
                    if (destroyed || ctx.isDestroyed() || requestSequence !== saveRequestSequence) return;
                    if (!data || !data.success || !data.design) throw new Error((data && (data.error || data.message)) || 'Design could not be saved.');
                    var record = data.design;
                    // Deleted while this save was in flight: a late reply must not bring it back.
                    if (deletedDesignIds[Number(record.id)] === true) return;
                    // DRAFT SAVE contract: carry the derived readiness problems
                    // onto the record so the option + publish checklist can show
                    // "not publish-ready" without hiding any failure.
                    record.draft_problems = data.draft_problems || [];
                    upsertSavedDesign(record);
                    // Another Design was loaded meanwhile: list it, leave the editor alone.
                    if (generation !== draftGeneration) return;
                    setDesignSelection(String(record.id));
                    if (revision === editRevision) {
                        restoreSavedDesign(record);
                        setDesignStatus('Design saved.');
                    } else {
                        setSavedBaseline(record);
                        refreshDirtyState();
                        setDesignStatus('Saved the submitted snapshot; newer edits remain unsaved.');
                    }
                    rememberLastDesign(record.id);
                    updateDesignControls();
                    announceDesignSaved(record);
                }).catch(function (error) {
                    if (creating) createInFlight = false;
                    if (destroyed || ctx.isDestroyed() || requestSequence !== saveRequestSequence) return;
                    // A save for a Design deleted meanwhile must not replace the delete's outcome with its error.
                    if (body.id != null && deletedDesignIds[Number(body.id)] === true) return;
                    if (generation !== draftGeneration) return;
                    setDesignStatus(error && error.message ? error.message : 'Design could not be saved.', true);
                }).then(function () {
                    if (!destroyed && !ctx.isDestroyed() && requestSequence === saveRequestSequence && designSaveButton) designSaveButton.disabled = false;
                });
            });
            ctx.on(designLoadButton, 'click', function () {
                var record = selectedSavedDesign();
                if (!record) { setDesignStatus('Choose a saved design to load.', true); return; }
                if (dirty && !confirmAction('Discard the unsaved changes to the current design and load “' + (record.name || 'this design') + '”?')) {
                    setDesignStatus('Load cancelled. Your unsaved changes are still here.');
                    return;
                }
                if (!restoreSavedDesign(record)) return;
                setDesignStatus('Loaded “' + (record.name || 'saved design') + '”.');
            });
            ctx.on(designDeleteButton, 'click', function () {
                // A DELETE is already pending: send no second one, even if this click got past the disabled button.
                if (deleteInFlightId !== null) return;
                var record = selectedSavedDesign();
                if (!record) { setDesignStatus('Choose a saved design to delete.', true); return; }
                var message = 'Delete “' + (record.name || 'this design') + '”? This cannot be undone.';
                if (dirty && Number(record.id) === Number(currentDesignId)) message += ' Its unsaved changes will also be discarded.';
                if (!confirmAction(message)) { setDesignStatus('Delete cancelled.'); return; }
                var deletingId = Number(record.id);
                var unconfirmed = 'Could not confirm that the Design was deleted. Reload the page to check the saved list.';
                // Runs once the request has settled, on success or failure, so Delete and Load are
                // re-evaluated even if an outcome handler itself throws: Delete is never left stuck.
                var finish = function () {
                    deleteInFlightId = null;
                    if (!destroyed && !ctx.isDestroyed()) updateDesignControls();
                };
                deleteInFlightId = deletingId;
                updateDesignControls();
                setDesignStatus('Deleting saved design…');
                // ctx.fetch, not fetchJSON: fetchJSON throws a bare "HTTP <status>"
                // and drops the reply body, which carries the reason (for example,
                // a Publication blocks the delete). Read the envelope on failure too.
                // The Promise wrapper turns a synchronous throw into a rejection.
                new Promise(function (resolve) {
                    resolve(ctx.fetch(DESIGNS_URL + '/' + deletingId, { method: 'DELETE' }));
                }).then(function (response) {
                    if (!response || typeof response.json !== 'function') throw new Error(unconfirmed);
                    return response.json().catch(function () { return null; }).then(function (data) {
                        if (!response.ok) {
                            throw new Error((data && (data.error || data.message)) || 'Design could not be deleted (HTTP ' + response.status + ').');
                        }
                        if (!data || !data.success) throw new Error(unconfirmed);
                    });
                }, function () {
                    // The request failed in transit, so the server may or may not have removed the Design.
                    throw new Error(unconfirmed);
                }).then(function () {
                    if (destroyed || ctx.isDestroyed()) return;
                    deletedDesignIds[deletingId] = true;
                    designListRequestSequence += 1;
                    savedDesigns = savedDesigns.filter(function (item) { return Number(item.id) !== deletingId; });
                    // Clear the selection only while it still names the deleted Design; keep a newer choice.
                    if (lastDesignId() === String(deletingId)) rememberLastDesign(null);
                    if (designSelect && Number(designSelect.value) === deletingId) setDesignSelection('');
                    renderSavedDesigns();
                    if (Number(currentDesignId) === deletingId) resetToNewDesign();
                    setDesignStatus('Design deleted.');
                }).catch(function (error) {
                    if (destroyed || ctx.isDestroyed()) return;
                    setDesignStatus(error && error.message ? error.message : 'Design could not be deleted.', true);
                }).then(finish, finish);
            });
            if (window && typeof window.addEventListener === 'function') ctx.on(window, 'beforeunload', function (event) {
                if (!dirty) return;
                if (event.preventDefault) event.preventDefault();
                event.returnValue = '';
                return '';
            });
            if (doc && typeof doc.addEventListener === 'function') ctx.on(doc, 'htmx:beforeSwap', function (event) {
                var target = event && event.detail && event.detail.target;
                if (target && target !== root && !(target.contains && target.contains(root))) return;
                if (!dirty) return;
                if (confirmAction('You have unsaved Shop design changes. Leave this page and discard them?')) return;
                if (event && event.preventDefault) event.preventDefault();
                if (event && event.detail) event.detail.shouldSwap = false;
                // nav-lifecycle.js also listens for beforeSwap and unmounts
                // synchronously. Run in capture and stop that listener on a
                // declined guard, otherwise the editor state would be torn
                // down even though htmx's swap was cancelled.
                if (event && event.stopImmediatePropagation) event.stopImmediatePropagation();
            }, true);

            // Token catalog: a read-only reference rendered from the same catalog response the
            // product list uses. Definitions, aliases and wording come verbatim from the server
            // (text only, never HTML), so formatting-sensitive examples are preserved exactly.
            var tokenCatalog = [];
            function tokenMatches(entry, needle) {
                if (!needle) return true;
                var haystack = [entry.token, entry.label, entry.group, entry.description]
                    .concat(Array.isArray(entry.aliases) ? entry.aliases : []).join('\n').toLowerCase();
                return haystack.indexOf(needle) !== -1;
            }
            function copyToken(text) {
                var clip = window.navigator && window.navigator.clipboard;
                if (clip && clip.writeText) {
                    return clip.writeText(text).then(function () { return true; }, function () { return false; });
                }
                return Promise.resolve(false);
            }
            function renderTokenCatalog() {
                if (!tokenList) return;
                clear(tokenList);
                var needle = tokenSearch ? String(tokenSearch.value || '').trim().toLowerCase() : '';
                var shown = 0, lastGroup = null;
                tokenCatalog.forEach(function (entry) {
                    if (!tokenMatches(entry, needle)) return;
                    if (entry.group !== lastGroup) {
                        lastGroup = entry.group;
                        tokenList.appendChild(make(doc, 'h4', 'sd-token-group-title', entry.group || 'Other'));
                    }
                    var card = make(doc, 'div', 'sd-token-entry');
                    var head = make(doc, 'div', 'sd-token-head');
                    head.appendChild(make(doc, 'code', 'sd-token-name', entry.token));
                    var copy = make(doc, 'button', 'btn btn-secondary sd-token-copy', 'Copy');
                    copy.type = 'button';
                    copy.addEventListener('click', function () {
                        copyToken(entry.token).then(function (ok) {
                            if (tokenStatus && !ctx.isDestroyed()) {
                                tokenStatus.textContent = ok ? 'Copied ' + entry.token + '.' : 'Copy is unavailable here; select the token text instead.';
                            }
                        });
                    });
                    head.appendChild(copy); card.appendChild(head);
                    if (entry.label) card.appendChild(make(doc, 'div', 'sd-token-label', entry.label));
                    card.appendChild(make(doc, 'div', 'sd-muted', entry.description || ''));
                    if (Array.isArray(entry.aliases) && entry.aliases.length) {
                        card.appendChild(make(doc, 'div', 'sd-muted', 'Also accepts: ' + entry.aliases.join(', ')));
                    }
                    tokenList.appendChild(card); shown += 1;
                });
                if (tokenStatus) {
                    tokenStatus.textContent = !tokenCatalog.length ? 'Token catalog unavailable.'
                        : shown ? (needle ? shown + ' of ' + tokenCatalog.length + ' tokens' : tokenCatalog.length + ' tokens')
                            : 'No tokens match “' + needle + '”.';
                }
            }
            if (tokenSearch) ctx.on(tokenSearch, 'input', renderTokenCatalog);

            loadSavedDesignList();
            Promise.all([ctx.fetchJSON(CATALOG_URL), ctx.fetchJSON(CATEGORIES_URL)]).then(function (responses) {
                if (ctx.isDestroyed()) return;
                var catalog = responses[0] || {}; var categoryData = responses[1] || {};
                catalogProducts = Array.isArray(catalog.products) ? catalog.products : [];
                categories = Array.isArray(categoryData.categories) ? categoryData.categories : [];
                tokenCatalog = Array.isArray(catalog.tokens) ? catalog.tokens.filter(function (t) { return t && typeof t.token === 'string'; }) : [];
                renderTokenCatalog();
                renderCategoryFilter(); renderCategoryManager(); renderCatalog();
                catalogLoaded = true;
                updateDesignControls();
                var rootProductCount = catalogProducts.filter(isRootProduct).length;
                if (catalogStatus) catalogStatus.textContent = rootProductCount + ' live root products';
                var names = Array.isArray(catalog.templates) ? catalog.templates : [];
                names.forEach(function (name) { var option = make(doc, 'option', '', typeof name === 'string' ? name : name.name); option.value = typeof name === 'string' ? name : name.name; templateSelect.appendChild(option); });
                setStatus('Catalog loaded. Product details are live and read-only.');
            }).catch(function () {
                if (ctx.isDestroyed()) return;
                catalogProducts = []; categories = []; renderCategoryFilter(); renderCategoryManager(); renderCatalog();
                tokenCatalog = []; renderTokenCatalog();
                catalogLoaded = true;
                updateDesignControls();
                if (catalogStatus) catalogStatus.textContent = 'Could not load the catalog.';
                setStatus('Could not load products/categories. Refresh and try again.', true);
            });

            this._cleanup = function () {
                destroyed = true; loadSequence += 1; actionValidationSequence += 1; optionFamilySequence += 1;
                if (autoPreviewTimer !== null) { clearTimeout(autoPreviewTimer); autoPreviewTimer = null; }
                if (autosaveTimer !== null) { clearTimeout(autosaveTimer); autosaveTimer = null; }
                if (unsubscribeDocument) unsubscribeDocument();
                if (previewApi) previewApi.destroy();
                if (rail) rail.destroy(); if (inspector) inspector.destroy(); if (editorStore) editorStore.destroy();
            };
        },
        destroy: function () { if (this._cleanup) this._cleanup(); },
    });
})(window.NERO);
