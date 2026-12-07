# Shop Designer UX — Milestone M2 (D5) — Automatic Design Check

Branch: arena/5915593c-nilive-bot · 2026-12-06 · Status: complete, awaiting user review
Scope: D5 ONLY. No storage/backend/purchase/publication changes. No commit/PR/deploy.

## Files changed by M2 (11): dashboard/static/css/shop-designer.css, dashboard/static/js/shop-designer.js,
dashboard/templates/manage/shopdesigner.html + 8 test files (actions, button_emoji, catalog, live_ux,
persistence, preview, preview_save_publications, select_menus). presentation.js = M1 only (untouched by M2).

## Test results
- Affected JS files individually: 8/8 exit 0 (actions 47, preview 31, button_emoji 10, select_menus 26, preview_save_publications 25, live_ux 35, catalog 28, persistence 74).
- Full JS suite run 1: 34/35 exit 1 (state-classification bug found: structured 400 arrives via requestJSON throw → mapped to error instead of problems; FIXED).
- Full JS suite run 2: 35/35 exit 0 (PATH=$HOME/.cache/nilive-test-env/bin:$PATH bash scripts/run_js_tests.sh).
- Python regression: 69 passed + 29 subtests, exit 0 (unchanged backend proof).

## Live Chromium check (real timers): 14/14 — no Validate button anywhere; Design Check panel states
checking/valid|warnings/problems/error all verified with screenshots in /tmp/nilive-preview/verify/m2_check_*.png.

## Remaining 'Validate' strings: ZERO in user-visible UI. Internal only: validateActionDraft/invalidatePreview/
validateDocument identifiers, NERO.embed.validate module, and comments (incl. one explaining NO manual fallback).

## M2-only diff (M1-approved state → current; M1 diff was delivered in the M1 review):
```diff
--- a/dashboard/static/css/shop-designer.css	2026-12-06 22:59:18.582627431 +0000
+++ dashboard/static/css/shop-designer.css	2026-12-06 22:50:27.139943154 +0000
@@ -76,6 +76,15 @@
 .sd-preview-details { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 14px; }
 .sd-preview-detail { min-width: 0; border: 1px solid var(--border); border-radius: 8px; padding: 12px; background: var(--bg2); }
 .sd-preview-detail h3 { margin-bottom: 10px; }
+/* M2 (D5): unified Design Check panel — one place for check state. */
+.sd-design-check { border: 1px solid var(--border); border-radius: 8px; padding: 12px; background: var(--bg2); margin-bottom: 12px; }
+.sd-design-check h3 { font-size: 11px; font-weight: 600; letter-spacing: .06em; text-transform: uppercase; color: var(--text2); margin-bottom: 8px; }
+.sd-check-line { margin: 0 0 6px; font-size: 13px; font-weight: 600; min-height: 20px; }
+.sd-check-line.sd-check-checking { color: var(--text2); }
+.sd-check-line.sd-check-valid { color: var(--success, #3fb950); }
+.sd-check-line.sd-check-warnings { color: var(--warning, #d29922); }
+.sd-check-line.sd-check-problems { color: var(--danger, #f85149); }
+.sd-check-line.sd-check-error { color: var(--danger, #f85149); }
 .sd-presentation { display: grid; gap: 14px; min-width: 0; }
 .sd-presentation h2 { margin: 0; font-size: 16px; }
 .sd-template-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
--- a/dashboard/static/js/shop-designer.js	2026-12-06 22:59:18.818628623 +0000
+++ dashboard/static/js/shop-designer.js	2026-12-06 22:55:15.269398483 +0000
@@ -71,6 +71,7 @@
             var actionSourceLabel = root.querySelector('#sd-action-source-label');
             var actionSourceHint = root.querySelector('#sd-action-source-hint');
             var modeHint = root.querySelector('#sd-mode-hint');
+            var designCheckStatus = root.querySelector('#sd-design-check-status');
             var actionProductSelect = root.querySelector('#sd-action-product');
             var actionEntryLabel = root.querySelector('#sd-action-entry-label');
             var actionAddButton = root.querySelector('#sd-action-add');
@@ -193,6 +194,23 @@
                 designStatus.className = isError ? 'sd-design-status sd-error' : 'sd-design-status';
             }
 
+            // M2 (D5): the unified Design Check panel state. Five states only —
+            // checking / valid / warnings / problems / error — surfaced in ONE
+            // place; the detail lines below it carry the specific diagnostics.
+            var DESIGN_CHECK_TEXT = {
+                checking: 'Checking the design automatically…',
+                valid: 'Design is valid.',
+                warnings: 'Design is valid — preview warnings need review.',
+                problems: 'Problems block preview or publish.',
+                error: 'Request failed or the connection is unavailable.',
+            };
+            function setDesignCheck(state) {
+                if (!designCheckStatus) return;
+                designCheckStatus.textContent = DESIGN_CHECK_TEXT[state] || '';
+                designCheckStatus.className = 'sd-check-line sd-check-' + state;
+                designCheckStatus.setAttribute('data-check-state', state);
+            }
+
             function cloneJson(value) {
                 return value == null ? value : JSON.parse(JSON.stringify(value));
             }
@@ -274,9 +292,10 @@
             }
 
             // ── Phase A (Message First): live preview + auto-save ────────────
-            // Debounced timers drive both features. Where no timer API exists
-            // (some minimal embedders/tests), both degrade to the previous
-            // manual-only behavior instead of breaking the editor.
+            // Debounced timers drive both features. There is NO manual
+            // Validate/Refresh fallback anywhere: environments without a timer
+            // API cannot auto-check (test harnesses must provide timers or
+            // exercise the scheduler directly); browsers always have timers.
             var hasTimers = typeof setTimeout === 'function' && typeof clearTimeout === 'function';
             function setAutosaveStatus(text, kind) {
                 if (!autosaveStatus) return;
@@ -471,7 +490,7 @@
                 renderEmojiResults(results);
                 if (changed) {
                     renderCatalog();
-                    invalidatePreview('Prepared emoji data changed. Validate action to refresh the read-only preview.');
+                    invalidatePreview('Prepared emoji data changed — refreshing the preview automatically.');
                 }
             }
 
@@ -660,7 +679,8 @@
             function invalidatePreview(message) {
                 actionValidationSequence += 1;
                 clearPreviewOutput();
-                if (previewStatus) previewStatus.textContent = message || 'Draft changed. Validate action to refresh the complete-design preview.';
+                setDesignCheck('checking');
+                if (previewStatus) previewStatus.textContent = message || 'Draft changed — rechecking the design automatically.';
                 if (!suppressDirty) {
                     editRevision += 1;
                     refreshDirtyState();
@@ -1248,9 +1268,9 @@
                 draft.action.menus.push({ placeholder: 'Select Menu ' + (draft.action.menus.length + 1) + '…' });
                 actionMenuTargetIndex = draft.action.menus.length - 1;
                 renderActionEntries();
-                invalidatePreview('Select Menu added. Assign at least one choice to every menu before validating.');
+                invalidatePreview('Select Menu added. Assign at least one choice to every menu.');
                 if (actionValidationLine) actionValidationLine.textContent =
-                    'Select Menu added. Assign at least one choice to every menu before validating.';
+                    'Select Menu added. Assign at least one choice to every menu.';
             }
 
             function reorderSelectMenu(index, direction, button) {
@@ -1524,6 +1544,7 @@
                 var minEntries = selectMode ? selectOptionsMinimum() : 1;
                 if (optionSelectMode && (optionRootId === null || !isRostered(optionRootId))) {
                     clearPreviewOutput();
+                    setDesignCheck('problems');
                     var rootRequired = 'Choose a root product in this design for the Select Menu options source.';
                     if (actionValidationLine) actionValidationLine.textContent = rootRequired;
                     if (previewStatus) previewStatus.textContent = rootRequired;
@@ -1540,6 +1561,7 @@
                     (draft.action.entries.length < 1 || draft.action.entries.length > 25);
                 if (!draft.products.length || menuCountInvalid || buttonEntryInvalid) {
                     clearPreviewOutput();
+                    setDesignCheck('problems');
                     var menuDetails = counts.map(function (count, index) {
                         return 'Menu ' + (index + 1) + ': ' + count;
                     }).join('; ');
@@ -1558,6 +1580,7 @@
                     if (previewStatus) previewStatus.textContent = incomplete;
                     return;
                 }
+                setDesignCheck('checking');
                 if (actionValidationLine) actionValidationLine.textContent = 'Resolving complete design through the existing Shop pipeline…';
                 if (previewStatus) previewStatus.textContent = 'Loading complete-design preview…';
                 clearPreviewOutput();
@@ -1600,6 +1623,7 @@
                         var message = data && data.error ? data.error : 'Complete-design preview failed.';
                         if (data && data.problems && data.problems.length) message = data.problems[0].message || message;
                         clearPreviewOutput();
+                        setDesignCheck('problems');
                         if (actionValidationLine) actionValidationLine.textContent = message;
                         if (previewStatus) previewStatus.textContent = message;
                         return;
@@ -1609,6 +1633,7 @@
                     var entries = built.entries || [];
                     var warnings = data.preview.warnings || [];
                     var kindLabel = selectMode ? 'Select Menu choice' : 'green button';
+                    setDesignCheck(warnings.length ? 'warnings' : 'valid');
                     if (actionValidationLine) {
                         actionValidationLine.textContent = warnings.length
                             ? 'Built ' + entries.length + ' ' + kindLabel + (entries.length === 1 ? '' : 's') + ' with ' + warnings.length + ' warning(s): ' + (warnings[0].message || 'review the Shop validation warnings.')
@@ -1618,6 +1643,11 @@
                 }).catch(function (error) {
                     if (destroyed || ctx.isDestroyed() || sequence !== actionValidationSequence) return;
                     clearPreviewOutput();
+                    // A structured 4xx body is the server describing blocking
+                    // problems; transport failures, 5xx, and unreadable bodies
+                    // are request/connection errors.
+                    var structuredRejection = !!(error && error.data && error.status >= 400 && error.status < 500);
+                    setDesignCheck(structuredRejection ? 'problems' : 'error');
                     var message = error && error.message ? error.message : 'Complete-design preview request failed.';
                     if (actionValidationLine) actionValidationLine.textContent = message;
                     if (previewStatus) previewStatus.textContent = message;
@@ -1657,8 +1687,8 @@
                 showActionContext(draft.action.entries.length - 1);
                 invalidatePreview();
                 if (actionValidationLine) actionValidationLine.textContent = isSelectAction()
-                    ? 'Choice added to Select Menu ' + (menuIndex + 1) + '. Each configured menu needs at least ' + selectOptionsMinimum() + ' choice before validating.'
-                    : 'Button added. Validate when the mapping is ready.';
+                    ? 'Choice added to Select Menu ' + (menuIndex + 1) + '. Each configured menu needs at least ' + selectOptionsMinimum() + ' choice.'
+                    : 'Button added.';
             }
 
             // D4: the Mode selector carries a live description of what the member
@@ -1857,7 +1887,7 @@
                 } else return;
                 invalidatePreview();
                 if (actionValidationLine) actionValidationLine.textContent =
-                    'Select Menu ' + (index + 1) + ' placeholder changed. Validate to refresh the preview.';
+                    'Select Menu ' + (index + 1) + ' placeholder changed.';
             });
             ctx.on(actionMenuSettingsList, 'click', function (event) {
                 var button = event.target;
@@ -1879,7 +1909,6 @@
                 renderActionEntries();
             });
             ctx.on(actionAddButton, 'click', addActionEntry);
-            ctx.on(root.querySelector('#sd-action-validate'), 'click', validateActionDraft);
             ctx.on(actionEntryList, 'input', function (event) {
                 var input = event.target;
                 if (!input || !input.getAttribute) return;
@@ -1894,10 +1923,10 @@
                 showActionContext(index);
                 invalidatePreview();
                 if (actionValidationLine) actionValidationLine.textContent = isOptionSelect()
-                    ? 'Select Menu configuration changed. Validate to check it with the existing Shop pipeline.'
+                    ? 'Select Menu configuration changed.'
                     : (isProductSelect()
-                        ? 'Select Menu configuration changed. Validate to check it with the existing Shop pipeline.'
-                        : 'Button configuration changed. Validate to check it with the existing Shop pipeline.');
+                        ? 'Select Menu configuration changed.'
+                        : 'Button configuration changed.');
             });
             ctx.on(actionEntryList, 'change', function (event) {
                 var select = event.target;
@@ -1918,7 +1947,7 @@
                 showActionContext(index);
                 invalidatePreview();
                 if (actionValidationLine) actionValidationLine.textContent =
-                    'Choice moved to Select Menu ' + (menuIndex + 1) + '. Validate to refresh the preview.';
+                    'Choice moved to Select Menu ' + (menuIndex + 1) + '.';
             });
             ctx.on(actionEntryList, 'click', function (event) {
                 var button = event.target;
@@ -1942,8 +1971,8 @@
                     showActionContext(targetIndex);
                     invalidatePreview();
                     if (actionValidationLine) actionValidationLine.textContent = isSelectAction()
-                        ? 'Select entry order changed. Validate when the mapping is ready.'
-                        : 'Button order changed. Validate when the mapping is ready.';
+                        ? 'Select entry order changed.'
+                        : 'Button order changed.';
                     restoreViewState(viewState, hadFocus ? preferredRowControl(entryNode, 'data-action-operation', operation) : null);
                     return;
                 }
@@ -1955,8 +1984,8 @@
                 else setContextInspector('Purchase action', ['Action kind: ' + actionKindDisplay(draft.action.kind), 'No action entries configured.']);
                 invalidatePreview();
                 if (actionValidationLine) actionValidationLine.textContent = isSelectAction()
-                    ? 'Select entry order changed. Validate when the mapping is ready.'
-                    : 'Button order changed. Validate when the mapping is ready.';
+                    ? 'Select entry order changed.'
+                    : 'Button order changed.';
             });
 
             function inferOptionRoot(action) {
@@ -2038,7 +2067,7 @@
                 suppressDirty = false;
                 refreshDirtyState();
                 clearPreviewOutput();
-                invalidatePreview('Loaded saved design. Validate the action to rebuild its preview.');
+                invalidatePreview('Loaded saved design.');
                 if (optionRootId !== null) loadOptionFamily(optionRootId);
                 else if (draft.action.kind === 'option_select' && draft.action.entries.length && actionValidationLine) {
                     actionValidationLine.textContent = 'Select Menu option entries are retained, but their root product is not present in the live direct-option relationships.';
--- a/dashboard/templates/manage/shopdesigner.html	2026-12-06 22:59:18.818628623 +0000
+++ dashboard/templates/manage/shopdesigner.html	2026-12-06 22:49:17.123589510 +0000
@@ -68,7 +68,6 @@
                             <label class="sd-filter-label" for="sd-template">Start from template</label>
                             <select id="sd-template" class="form-input"><option value="">Blank presentation</option></select>
                         </div>
-                        <div id="sd-validation" class="sd-muted" role="status" aria-live="polite"></div>
                         <div class="sd-editor-grid">
                             <nav class="sd-embed-rail" aria-label="Embed structure">
                                 <h3>Embeds</h3>
@@ -121,10 +120,8 @@
                         </div>
                         <ol id="sd-action-entries" class="sd-action-list" aria-label="Ordered purchase action entries"></ol>
                         <div class="sd-action-footer">
-                            <button id="sd-action-validate" class="btn btn-secondary" type="button">Validate action</button>
-                            <span class="sd-muted">Uses the existing read-only Shop design pipeline; no publication. The preview beside this panel also refreshes automatically as you edit.</span>
+                            <span class="sd-muted">Uses the existing read-only Shop design pipeline; no publication. The Design Check panel refreshes automatically as you edit.</span>
                         </div>
-                        <div id="sd-action-validation" class="sd-muted" role="status" aria-live="polite">Add rostered products to configure an action.</div>
                     </section>
                 </section>
 
@@ -134,8 +131,14 @@
                             <h2 id="sd-preview-title">Live preview</h2>
                             <p class="sd-muted">Resolved by the existing Shop preview pipeline and refreshed automatically as you edit. Read-only; no purchase is executed.</p>
                         </div>
-                        <span id="sd-preview-status" class="sd-muted" role="status" aria-live="polite">Configure products and a purchase action, then validate to preview.</span>
                     </div>
+                    <section id="sd-design-check" class="sd-design-check" aria-labelledby="sd-design-check-title">
+                        <h3 id="sd-design-check-title">Design Check</h3>
+                        <p id="sd-design-check-status" class="sd-check-line" role="status" aria-live="polite" data-check-state="checking">Checking the design automatically…</p>
+                        <div id="sd-validation" class="sd-muted" role="status" aria-live="polite"></div>
+                        <div id="sd-action-validation" class="sd-muted" role="status" aria-live="polite">Add rostered products to configure an action.</div>
+                        <span id="sd-preview-status" class="sd-muted" role="status" aria-live="polite">Configure products and a purchase action to preview.</span>
+                    </section>
                     <div class="sp-preview-frame">
                         <div id="sd-preview-mount" class="sp-preview-mount eb-preview-box"></div>
                         <div id="sd-preview-purchase" class="sp-purchase" hidden></div>
--- a/scripts/test_shop_designer_actions.js	2026-12-06 22:59:18.818628623 +0000
+++ scripts/test_shop_designer_actions.js	2026-12-06 22:52:25.628541637 +0000
@@ -42,6 +42,9 @@
     root.querySelector('#sd-action-add').dispatch('click');
 }
 async function tick() { await new Promise(resolve => setTimeout(resolve, 0)); }
+// M2 (D5): validation is automatic only — no manual button. Tests provide
+// timers and wait past the 400ms debounce for the scheduler to fire once.
+async function autoCheck() { await new Promise(resolve => setTimeout(resolve, 480)); await tick(); await tick(); }
 function selectPlaceholder(root, index) {
     return root.querySelector('#sd-action-menus').querySelectorAll('input').find(function (input) {
         return input.getAttribute('data-menu-index') === String(index || 0);
@@ -100,7 +103,10 @@
     await tick();
 
     assert(root.querySelector('#sd-action') !== null, 'Buttons action editor is mounted');
-    assert(root.querySelector('#sd-action-product') !== null && root.querySelector('#sd-action-validate') !== null, 'editor exposes roster mapping and explicit existing-pipeline validation');
+    assert(root.querySelector('#sd-action-product') !== null, 'editor exposes roster mapping');
+    assert(root.querySelector('#sd-action-validate') === null && root.querySelector('#sd-design-check-status') !== null
+        && root.querySelector('#sd-design-check') !== null,
+        'no manual Validate button exists; the unified Design Check panel drives automatic validation');
     assert(root.querySelector('#sd-action-kind') !== null && root.querySelector('#sd-action-kind').children.map(option => option.getAttribute('value')).join(',') === 'buttons,select_menu', 'Buttons and the merged Select Menu kind are exposed', root.querySelector('#sd-action-kind').children.map(option => option.getAttribute('value')).join(','));
     assert(root.querySelector('#sd-action-source') !== null && root.querySelector('#sd-action-source').children.map(option => option.getAttribute('value')).join(',') === 'products,options', 'Select Menu exposes the two per-design choice sources', root.querySelector('#sd-action-source').children.map(option => option.getAttribute('value')).join(','));
     assert(root.querySelector('#sd-action-style') === null, 'button style remains fixed green');
@@ -131,8 +137,7 @@
     assert(entries.map(entry => Number(entry.getAttribute('data-action-product-id'))).join(',') === '2,7', 'action entries reorder independently of products[]');
     assert(rosterIds(root).join(',') === rosterBefore, 'reordering action entries leaves Region A products[] unchanged');
 
-    root.querySelector('#sd-action-validate').dispatch('click');
-    await tick();
+    await autoCheck();
     const validationCall = calls.find(call => call.url === '/api/shop-publisher/preview');
     assert(validationCall && validationCall.method === 'POST', 'validation calls only the existing complete-design preview endpoint');
     assert(validationCall && JSON.stringify(validationCall.body.products) === JSON.stringify([7, 2]), 'validation and preview receive the unchanged root-only Region A roster');
@@ -171,8 +176,7 @@
     sourceSelect.value = 'products'; sourceSelect.dispatch('change');
     assert(root.querySelector('#sd-action-product').children.map(option => option.value).join(',') === ',2', 'Product Select choices exclude option rows and remain limited to rostered roots');
     const previewCountBeforeMinimum = calls.filter(call => call.url === '/api/shop-publisher/preview').length;
-    root.querySelector('#sd-action-validate').dispatch('click');
-    await tick();
+    await autoCheck();
     const oneChoiceCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
     assert(calls.filter(call => call.url === '/api/shop-publisher/preview').length === previewCountBeforeMinimum + 1 &&
         oneChoiceCall.body.action.entries.length === 1,
@@ -189,8 +193,7 @@
     emoji.value = '🗡️'; productSelectEntries.dispatch('input', { target: emoji });
     const placeholder = selectPlaceholder(root, 0);
     placeholder.value = 'Pick one'; root.querySelector('#sd-action-menus').dispatch('input', { target: placeholder });
-    root.querySelector('#sd-action-validate').dispatch('click');
-    await tick();
+    await autoCheck();
     const selectCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
     assert(selectCall.body.action.kind === 'product_select' && selectCall.body.action.entries.length === 2, 'Product Select preview request carries the selected action kind and entries');
     assert(selectCall.body.action.entries.map(entry => entry.product_id).join(',') === '7,2', 'Product Select entry ordering follows action.entries');
@@ -209,7 +212,7 @@
     assert(familyCall && familyCall.method === 'GET', 'the selected roster root loads its direct family through the existing read endpoint');
     assert(root.querySelector('#sd-action-product').children.map(option => option.value).join(',') === ',8,10', 'only direct options of the selected family are offered; root, other-family option, and chained option are excluded');
     const noOptionPreviewCount = calls.filter(call => call.url === '/api/shop-publisher/preview').length;
-    root.querySelector('#sd-action-validate').dispatch('click');
+    await autoCheck();
     assert(calls.filter(call => call.url === '/api/shop-publisher/preview').length === noOptionPreviewCount &&
         root.querySelector('#sd-action-validation').textContent.includes('Menu 1: 0'),
         'Option Select requires at least one choice in each configured menu');
@@ -227,8 +230,7 @@
     optionEmoji.value = '📅'; optionEntries.dispatch('input', { target: optionEmoji });
     const optionPlaceholder = selectPlaceholder(root, 0);
     optionPlaceholder.value = 'Choose duration'; root.querySelector('#sd-action-menus').dispatch('input', { target: optionPlaceholder });
-    root.querySelector('#sd-action-validate').dispatch('click');
-    await tick();
+    await autoCheck();
     const optionCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
     assert(optionCall.body.action.kind === 'option_select' && optionCall.body.products.join(',') === '7,2', 'Option Select Preview uses option entries under the selected roster root without adding a root entry');
     assert(optionCall.body.action.entries.map(entry => entry.product_id).join(',') === '8,10', 'Option Select Preview preserves entry ordering');
--- a/scripts/test_shop_designer_button_emoji.js	2026-12-06 22:59:18.730628180 +0000
+++ scripts/test_shop_designer_button_emoji.js	2026-12-06 22:53:21.596824315 +0000
@@ -20,6 +20,8 @@
 }
 async function tick() { await new Promise(resolve => setTimeout(resolve, 0)); }
 async function settle() { for (let i = 0; i < 5; i += 1) await tick(); }
+// M2 (D5): validation is automatic only — wait past the 400ms debounce.
+async function autoCheck() { await new Promise(resolve => setTimeout(resolve, 480)); await tick(); await tick(); }
 
 const rootDir = path.join(__dirname, '..');
 const js = (...parts) => path.join(rootDir, 'dashboard', 'static', 'js', ...parts);
@@ -165,8 +167,7 @@
         setButtonLabel(PRODUCTS[index].id, LABELS[index]);
     }
 
-    root.querySelector('#sd-action-validate').dispatch('click');
-    await settle();
+    await autoCheck();
     const previewCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
     assert(previewCall && previewCall.body.action.kind === 'buttons' &&
         previewCall.body.action.entries.map(entry => entry.label).join('|') === LABELS.join('|'),
@@ -220,8 +221,7 @@
     });
     assert(restored.join('|') === LABELS.join('|'),
         'a fresh Designer load restores the exact original custom-emoji label syntax');
-    nextRoot.querySelector('#sd-action-validate').dispatch('click');
-    await settle();
+    await autoCheck();
     const restoredPreview = nextRoot.querySelector('#sd-preview-purchase');
     assert(restoredPreview.querySelectorAll('.sp-buy-button')[0].querySelectorAll('img').length === 1 &&
         restoredPreview.querySelectorAll('.sp-buy-button')[1].querySelectorAll('img').length === 1,
@@ -233,8 +233,7 @@
         input.getAttribute('data-action-field') === 'label');
     prestigeLabel.value = 'Prestige ' + PRESTIGE_VI;
     nextRoot.querySelector('#sd-action-entries').dispatch('input', { target: prestigeLabel });
-    nextRoot.querySelector('#sd-action-validate').dispatch('click');
-    await settle();
+    await autoCheck();
     const prestigePreviewButton = nextRoot.querySelector('#sd-preview-purchase')
         .querySelectorAll('.sp-buy-button')[0];
     const prestigePreviewEmoji = prestigePreviewButton.querySelectorAll('img')[0];
--- a/scripts/test_shop_designer_catalog.js	2026-12-06 22:59:18.818628623 +0000
+++ scripts/test_shop_designer_catalog.js	2026-12-06 22:53:46.968952470 +0000
@@ -86,6 +86,9 @@
         },
         isDestroyed: function () { return false; },
     };
+    // M2 (D5): this file tests catalog isolation, not the check pipeline —
+    // park the auto-check debounce so no preview request can race its asserts.
+    root.setAttribute('data-auto-preview-ms', '600000');
     pageModule.init(root, ctx);
     await new Promise(resolve => setTimeout(resolve, 0));
 
@@ -179,9 +182,10 @@
         call.method !== 'GET' || call.url === '/api/shop-publisher/preview' || /products\/category/.test(call.url));
     assert(forbiddenRequests.length === 0,
         'Region A makes no persistence writes, preview requests, or category mutations');
-    assert(root.querySelector('#sd-action') !== null && root.querySelector('#sd-action-validate') !== null &&
+    assert(root.querySelector('#sd-action') !== null && root.querySelector('#sd-action-validate') === null &&
+        root.querySelector('#sd-design-check-status') !== null &&
         root.querySelector('#sd-preview') !== null,
-        'Region C action controls remain separate from the existing complete-design preview renderer');
+        'Region C action controls stay automatic-only (no manual Validate) and remain separate from the complete-design preview renderer');
     assert(root.querySelector('#sd-presentation') !== null && root.querySelector('#sd-mode') !== null,
         'Region B presentation controls are separate from the Region A roster');
 
--- a/scripts/test_shop_designer_live_ux.js	2026-12-06 22:59:18.730628180 +0000
+++ scripts/test_shop_designer_live_ux.js	2026-12-06 22:51:26.720244085 +0000
@@ -92,7 +92,7 @@
 }
 
 async function scenarioAutoPreview() {
-    console.log('▶ auto-preview: edits rebuild the preview without a manual Validate');
+    console.log('▶ auto-preview: edits rebuild the preview automatically (no manual button)');
     const a = bootDesigner();
     await tick();
     const available = a.root.querySelector('#sd-available');
@@ -105,12 +105,16 @@
 
     await sleep(60); // auto-preview debounce (10ms) has settled
     assert(a.pendingPreviews.length === 1, 'one debounced auto-preview request fires after the edit settles');
+    assert(a.root.querySelector('#sd-design-check-status').getAttribute('data-check-state') === 'checking',
+        'the Design Check panel reports the automatic check is running');
     assert(a.root.querySelector('#sd-preview-status').textContent.includes('Loading'),
-        'the auto preview shows the same loading state as the manual Validate');
+        'the automatic check shows the loading state in the Design Check panel');
     a.pendingPreviews[0].resolve(previewResponse('Auto welcome'));
     await tick(); await tick();
     assert(a.root.querySelector('#sd-preview-status').textContent.includes('Preview ready'),
         'the auto preview resolves to the normal ready state');
+    assert(a.root.querySelector('#sd-design-check-status').getAttribute('data-check-state') === 'valid',
+        'the Design Check panel reports the design is valid');
 
     // Two rapid edits coalesce into ONE request.
     const labelInput = a.root.querySelector('#sd-action-entries').querySelectorAll('input')
@@ -122,9 +126,15 @@
     await sleep(60);
     assert(a.pendingPreviews.length === 2, 'rapid successive edits coalesce into a single auto-preview request');
 
-    // The manual Validate button still works alongside the live behavior.
-    a.root.querySelector('#sd-action-validate').dispatch('click');
-    assert(a.pendingPreviews.length === 3, 'the Validate button still requests the preview explicitly');
+    // No further request fires once the design has settled.
+    await sleep(120);
+    assert(a.pendingPreviews.length === 2, 'no redundant re-check request fires after the design settles');
+
+    // M2 (D5): there is NO manual Validate/Refresh button — the automatic
+    // pipeline is the only driver, and the panel is the only status surface.
+    assert(a.root.querySelector('#sd-action-validate') === null, 'no manual Validate button exists anywhere');
+    assert(a.root.querySelector('#sd-design-check') !== null && a.root.querySelector('#sd-design-check-status') !== null,
+        'the unified Design Check panel is mounted');
 }
 
 async function scenarioAutosave() {
--- a/scripts/test_shop_designer_persistence.js	2026-12-06 22:59:18.818628623 +0000
+++ scripts/test_shop_designer_persistence.js	2026-12-06 22:53:47.560955461 +0000
@@ -142,6 +142,9 @@
         },
         isDestroyed() { return false; },
     };
+    // M2 (D5): persistence flows only — park the auto-check debounce; the
+    // check pipeline itself is covered by live_ux/actions/preview suites.
+    root.setAttribute('data-auto-preview-ms', '600000');
     page.init(root, ctx);
     const initialDesignStatus = root.querySelector('#sd-design-status').textContent;
     return { dom, window, root, page, sandbox, calls, records, ctx, initialDesignStatus,
--- a/scripts/test_shop_designer_preview.js	2026-12-06 22:59:18.822628644 +0000
+++ scripts/test_shop_designer_preview.js	2026-12-06 22:54:01.937028072 +0000
@@ -18,6 +18,8 @@
     return (node._text || '') + ' ' + (node._html || '') + ' ' + (node.children || []).map(deepText).join(' ');
 }
 async function tick() { await new Promise(resolve => setTimeout(resolve, 0)); }
+// M2 (D5): validation is automatic only — wait past the 400ms debounce.
+async function autoCheck() { await new Promise(resolve => setTimeout(resolve, 480)); await tick(); await tick(); }
 function selectPlaceholder(root, index) {
     return root.querySelector('#sd-action-menus').querySelectorAll('input').find(function (input) {
         return input.getAttribute('data-menu-index') === String(index || 0);
@@ -173,8 +175,8 @@
     const mapping = root.querySelector('#sd-action-product'); mapping.value = '7';
     root.querySelector('#sd-action-add').dispatch('click');
 
-    root.querySelector('#sd-action-validate').dispatch('click');
-    assert(pendingPreviews.length === 1, 'explicit validation requests the existing complete-design preview once');
+    await autoCheck();
+    assert(pendingPreviews.length === 1, 'the automatic check requests the existing complete-design preview once');
     assert(root.querySelector('#sd-preview-status').textContent.includes('Loading'), 'preview loading state is visible');
     assert(pendingPreviews[0].body.products.join(',') === '7' && pendingPreviews[0].body.presentation.content === templateDoc.content && pendingPreviews[0].body.action.kind === 'buttons', 'request carries products[], presentation, and Buttons action from current in-memory state');
 
@@ -182,7 +184,7 @@
     labelInput.value = 'New button label';
     root.querySelector('#sd-action-entries').dispatch('input', { target: labelInput });
     assert(root.querySelector('#sd-preview-status').textContent.includes('Draft changed'), 'editing while a response is pending invalidates and clears that preview');
-    root.querySelector('#sd-action-validate').dispatch('click');
+    await autoCheck();
     assert(pendingPreviews.length === 2 && pendingPreviews[1].body.action.entries[0].label === 'New button label', 'a newer preview request reflects the newer action state');
 
     pendingPreviews[1].resolve(previewResponse('Resolved welcome Zulu', 'Resolved Card Zulu', 'New button label'));
@@ -229,8 +231,8 @@
     const productSelectPlaceholder = selectPlaceholder(root, 0);
     productSelectPlaceholder.value = 'Pick one';
     root.querySelector('#sd-action-menus').dispatch('input', { target: productSelectPlaceholder });
-    root.querySelector('#sd-action-validate').dispatch('click');
-    assert(pendingPreviews.length === 3, 'Product Select validation makes one request to the existing Preview endpoint');
+    await autoCheck();
+    assert(pendingPreviews.length === 3, 'the automatic Select Menu check makes one request to the existing Preview endpoint');
     const selectBody = pendingPreviews[2].body;
     assert(selectBody.action.kind === 'product_select' && selectBody.action.entries.map(entry => entry.product_id).join(',') === '7,5', 'Product Select Preview request carries ordered root IDs');
     assert(selectBody.action.placeholder === 'Pick one' && selectBody.action.entries[1].label === 'Alpha choice' && selectBody.action.entries[1].description === 'Choose Alpha' && selectBody.action.entries[1].emoji === '⚔️', 'Product Select Preview request carries placeholder and entry presentation overrides');
@@ -255,8 +257,8 @@
     const optionSelectPlaceholder = selectPlaceholder(root, 0);
     optionSelectPlaceholder.value = 'Choose duration';
     root.querySelector('#sd-action-menus').dispatch('input', { target: optionSelectPlaceholder });
-    root.querySelector('#sd-action-validate').dispatch('click');
-    assert(pendingPreviews.length === 4, 'Option Select validation uses the existing Preview endpoint');
+    await autoCheck();
+    assert(pendingPreviews.length === 4, 'the automatic Option Select check uses the existing Preview endpoint');
     const optionRequest = pendingPreviews[3].body;
     assert(optionRequest.action.kind === 'option_select' && optionRequest.products.join(',') === '7,5' && optionRequest.action.entries.map(entry => entry.product_id).join(',') === '8,10', 'Option Select Preview request keeps the root roster separate from direct-option entries');
     pendingPreviews[3].resolve(optionSelectResponse());
--- a/scripts/test_shop_designer_preview_save_publications.js	2026-12-06 22:59:18.730628180 +0000
+++ scripts/test_shop_designer_preview_save_publications.js	2026-12-06 22:52:57.992705094 +0000
@@ -75,7 +75,18 @@
 }
 const q = (a, s) => a.root.querySelector(s);
 const text = n => !n ? '' : (n._text || '') + (n.children || []).map(text).join(' ');
-async function validate(a) { q(a, '#sd-action-validate').dispatch('click'); await tick(); await tick(); }
+const sleep = ms => new Promise(r => setTimeout(r, ms));
+let checkSeq = 0;
+// M2 (D5): no manual Validate button — each check is driven by a real edit
+// plus the automatic debounced pipeline (timers provided; 400ms debounce).
+async function validate(a) {
+    const entries = q(a, '#sd-action-entries');
+    const entry = entries.querySelectorAll('[data-action-entry]')[0];
+    const input = entry.querySelectorAll('input').find(n => n.getAttribute('data-action-field') === 'label');
+    input.value = 'Auto check ' + (++checkSeq);
+    entries.dispatch('input', { target: input });
+    await sleep(480); await tick(); await tick();
+}
 async function save(a, name) { q(a, '#sd-design-name').value = name; q(a, '#sd-design-name').dispatch('input'); q(a, '#sd-design-save').dispatch('click'); for (let i = 0; i < 6; i++) await tick(); }
 
 (async function () {
@@ -85,6 +96,7 @@
     await validate(a);
     assert(q(a, '#sd-preview-status').textContent === 'No product 7 in this guild.', 'a 400 with problems[] shows the first problem, not "HTTP 400"', q(a, '#sd-preview-status').textContent);
     assert(q(a, '#sd-action-validation').textContent === 'No product 7 in this guild.', 'the action validation line shows it too');
+    assert(q(a, '#sd-design-check-status').getAttribute('data-check-state') === 'problems', 'the Design Check panel reports the blocking-problems state');
     a.state.preview = res(400, {success: false, error: 'presentation.content must be text.', problems: []});
     await validate(a);
     assert(q(a, '#sd-preview-status').textContent === 'presentation.content must be text.', 'a 400 with only error shows the error text', q(a, '#sd-preview-status').textContent);
@@ -101,6 +113,7 @@
     await validate(a);
     assert(q(a, '#sd-preview-status').textContent === 'network down', 'a transport failure shows its message and is not a preview');
     assert(/No preview yet/.test(q(a, '#sd-preview-warnings').textContent), 'every failed preview leaves no stale result behind');
+    assert(q(a, '#sd-design-check-status').getAttribute('data-check-state') === 'error', 'a transport failure reports the request-failure state');
 
     console.log('B. Save shows the server\'s reason');
     a = await boot();
--- a/scripts/test_shop_designer_select_menus.js	2026-12-06 22:59:18.822628644 +0000
+++ scripts/test_shop_designer_select_menus.js	2026-12-06 22:53:23.576834316 +0000
@@ -20,6 +20,8 @@
 }
 async function tick() { await new Promise(resolve => setTimeout(resolve, 0)); }
 async function settle() { for (let i = 0; i < 5; i += 1) await tick(); }
+// M2 (D5): validation is automatic only — wait past the 400ms debounce.
+async function autoCheck() { await new Promise(resolve => setTimeout(resolve, 480)); await tick(); await tick(); }
 
 const rootDir = path.join(__dirname, '..');
 const js = (...parts) => path.join(rootDir, 'dashboard', 'static', 'js', ...parts);
@@ -263,8 +265,7 @@
         menuInput(2).value === 'Secondary colors' && menuCounts().join(',') === '6,7,7',
         'menus can be reordered without losing placeholders, assignments, or choices');
 
-    root.querySelector('#sd-action-validate').dispatch('click');
-    await settle();
+    await autoCheck();
     const previewCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
     assert(previewCall && previewCall.body.action.menus.length === 3 &&
         previewCall.body.action.menus.map(menu => menu.placeholder).join('|') ===
@@ -373,8 +374,7 @@
         menuCounts().join(',') === '25,25,25,25,25' &&
         root.querySelector('#sd-action-add').disabled,
         'the Designer supports five independently full menus (125 choices total) and rejects a 26th choice per menu');
-    root.querySelector('#sd-action-validate').dispatch('click');
-    await settle();
+    await autoCheck();
     const fullPreviewCall = calls.filter(call => call.url === '/api/shop-publisher/preview').slice(-1)[0];
     assert(fullPreviewCall && fullPreviewCall.body.action.menus.length === 5 &&
         fullPreviewCall.body.action.entries.length === 125 &&
```
