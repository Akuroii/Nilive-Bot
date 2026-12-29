/* ═══════════════════════════════════════════════════════════════
   Preview draft store — IndexedDB, per guild AND per format.

   Production equivalent: dashboard/static/js/embed/drafts.js (document
   envelope, debounced save, reported failures) plus
   dashboard/static/js/embed/asset-store.js (attachment BYTES, object-URL
   lifecycle). The prototype mirrors their split — document record in
   `drafts`, bytes in `assets` — so the wiring can move over without a
   data migration. It is intentionally tiny: no history, no revisions.

   Failure is reported, never thrown at the editor: saveDraft() rejects
   and the caller shows the error banner with a Retry button.
   ═══════════════════════════════════════════════════════════════ */
(function (root) {
    'use strict';

    const DB_NAME = 'nero_editor_preview';
    const DB_VERSION = 1;
    const DRAFTS = 'drafts';
    const ASSETS = 'assets';

    let dbPromise = null;

    // Failure injection: `?failSave=1` (or localStorage) makes the next N
    // saves fail, so the error state can be demonstrated and tested without
    // filling the disk. A real failure (quota, private mode) takes the same
    // code path.
    const params = new URLSearchParams(root.location.search);
    const forced = params.get('failSave') === '1' ||
        (root.localStorage && root.localStorage.getItem('nero-preview-fail-save') === '1');
    let forcedRemaining = forced ? Number(params.get('failSaveCount') || 1) : 0;

    function openDb() {
        if (dbPromise) return dbPromise;
        dbPromise = new Promise((resolve, reject) => {
            if (!root.indexedDB) {
                reject(new Error('This browser has no IndexedDB, so drafts cannot be stored.'));
                return;
            }
            const request = root.indexedDB.open(DB_NAME, DB_VERSION);
            request.onupgradeneeded = () => {
                const db = request.result;
                if (!db.objectStoreNames.contains(DRAFTS)) db.createObjectStore(DRAFTS, { keyPath: 'key' });
                if (!db.objectStoreNames.contains(ASSETS)) db.createObjectStore(ASSETS, { keyPath: 'id' });
            };
            request.onsuccess = () => resolve(request.result);
            request.onerror = () => reject(request.error || new Error('IndexedDB could not be opened.'));
        });
        return dbPromise;
    }

    function tx(db, stores, mode) {
        return db.transaction(stores, mode);
    }

    function requestToPromise(request) {
        return new Promise((resolve, reject) => {
            request.onsuccess = () => resolve(request.result);
            request.onerror = () => reject(request.error || new Error('Storage request failed.'));
        });
    }

    // ── several named drafts per server and format ───────────────
    // The record key stays `guild:format:<draftId>`; the id the page is
    // looking at lives in localStorage, so every existing call site keeps
    // working unchanged. `guild:format` (round 1–4) is migrated to the
    // `default` draft the first time it is seen.
    const ACTIVE_PREF = 'nero-proto-draft-';
    const DEFAULT_DRAFT = 'default';
    const DEFAULT_NAME = 'Draft 1';

    function store() {
        return root.localStorage || null;
    }

    function activeId(guildId, format) {
        const ls = store();
        if (!ls) return DEFAULT_DRAFT;
        return ls.getItem(ACTIVE_PREF + String(guildId) + ':' + (format === 'v2' ? 'v2' : 'classic')) || DEFAULT_DRAFT;
    }

    function setActive(guildId, format, id) {
        const ls = store();
        if (ls) ls.setItem(ACTIVE_PREF + String(guildId) + ':' + (format === 'v2' ? 'v2' : 'classic'), String(id));
    }

    function legacyKey(guildId, format) {
        return String(guildId) + ':' + (format === 'v2' ? 'v2' : 'classic');
    }

    function draftKey(guildId, format, id) {
        return legacyKey(guildId, format) + ':' + String(id || activeId(guildId, format));
    }

    async function listDrafts(guildId, format) {
        const db = await openDb();
        const prefix = legacyKey(guildId, format) + ':';
        const out = [];
        const storeRef = tx(db, [DRAFTS], 'readonly').objectStore(DRAFTS);
        await new Promise((resolve, reject) => {
            const request = storeRef.openCursor();
            request.onsuccess = () => {
                const cursor = request.result;
                if (!cursor) { resolve(); return; }
                const record = cursor.value || {};
                const key = String(record.key || '');
                if (key.indexOf(prefix) === 0 && key.indexOf(':restore') === -1
                    && key.indexOf(':row:') === -1 && key.indexOf(':binding') === -1) {
                    out.push({
                        id: key.slice(prefix.length),
                        name: record.name || DEFAULT_NAME,
                        updatedAt: record.updatedAt || null,
                        hasDoc: !!record.doc,
                    });
                }
                cursor.continue();
            };
            request.onerror = () => reject(request.error || new Error('Could not list drafts.'));
        });
        out.sort((a, b) => String(a.updatedAt || '').localeCompare(String(b.updatedAt || '')));
        return out;
    }

    // `doc` is optional: a starter opens a draft that already holds a message.
    // The record is written in the same transaction as the empty one, so a
    // starter draft never exists for a moment without its document.
    async function createDraft(guildId, format, name, doc) {
        const db = await openDb();
        const id = 'd' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
        const transaction = tx(db, [DRAFTS], 'readwrite');
        transaction.objectStore(DRAFTS).put({
            key: draftKey(guildId, format, id),
            guildId: String(guildId),
            format: format === 'v2' ? 'v2' : 'classic',
            name: String(name || DEFAULT_NAME).slice(0, 60),
            updatedAt: new Date().toISOString(),
            doc: doc || null,
        });
        await new Promise((resolve, reject) => {
            transaction.oncomplete = resolve;
            transaction.onerror = () => reject(transaction.error || new Error('Could not create the draft.'));
        });
        setActive(guildId, format, id);
        return id;
    }

    async function deleteDraftNamed(guildId, format, id) {
        const db = await openDb();
        const transaction = tx(db, [DRAFTS, ASSETS], 'readwrite');
        const drafts = transaction.objectStore(DRAFTS);
        const record = await requestToPromise(drafts.get(draftKey(guildId, format, id)));
        const files = record && record.doc ? (record.doc.blocks || []).reduce((list, block) => {
            if (block.type === 'attachments') block.files.forEach(f => list.push(f.assetId));
            return list;
        }, []) : [];
        drafts.delete(draftKey(guildId, format, id));
        drafts.delete(draftKey(guildId, format, id) + ':restore');
        drafts.delete(draftKey(guildId, format, id) + ':binding');
        const assets = transaction.objectStore(ASSETS);
        files.forEach(assetId => assets.delete(assetId));
        await new Promise((resolve, reject) => {
            transaction.oncomplete = resolve;
            transaction.onerror = () => reject(transaction.error || new Error('Draft delete failed.'));
        });
    }

    async function renameDraft(guildId, format, id, name) {
        const db = await openDb();
        const transaction = tx(db, [DRAFTS], 'readwrite');
        const drafts = transaction.objectStore(DRAFTS);
        const record = await requestToPromise(drafts.get(draftKey(guildId, format, id)));
        if (record) {
            record.name = String(name || DEFAULT_NAME).slice(0, 60);
            drafts.put(record);
        }
        await new Promise((resolve, reject) => {
            transaction.oncomplete = resolve;
            transaction.onerror = () => reject(transaction.error || new Error('Draft rename failed.'));
        });
    }

    async function loadDraft(guildId, format) {
        const db = await openDb();
        const store = tx(db, [DRAFTS], 'readonly').objectStore(DRAFTS);
        // One-time migration from the round 1–4 single-draft key.
        const legacy = await requestToPromise(store.get(legacyKey(guildId, format)));
        let record = await requestToPromise(store.get(draftKey(guildId, format)));
        if (!record && legacy) {
            const write = tx(db, [DRAFTS], 'readwrite');
            write.objectStore(DRAFTS).put(Object.assign({}, legacy, {
                key: draftKey(guildId, format, DEFAULT_DRAFT),
                name: legacy.name || DEFAULT_NAME,
            }));
            await new Promise((resolve) => { write.oncomplete = resolve; write.onerror = resolve; });
            record = legacy;
        }
        if (!record || !record.doc) {
            return {
                doc: null, assets: new Map(), name: record && record.name,
                template: (record && record.template) || await loadTemplateBinding(guildId, format),
            };
        }
        const binding = await loadTemplateBinding(guildId, format);
        const assets = new Map();
        const assetStore = tx(db, [ASSETS], 'readonly').objectStore(ASSETS);
        const names = (record.doc.blocks || []).reduce((list, block) => {
            if (block.type === 'attachments') block.files.forEach(f => list.push(f));
            return list;
        }, []);
        await Promise.all(names.map(async file => {
            const entry = await requestToPromise(assetStore.get(file.assetId));
            if (entry && entry.blob) assets.set(file.assetId, entry.blob);
        }));
        return {
            doc: record.doc, assets: assets, updatedAt: record.updatedAt,
            name: record.name || DEFAULT_NAME,
            // Which named template this draft was saved as, and the message as
            // it was at that moment: the footer's "saved / unsaved" answer has
            // to survive a reload, not just a re-render.
            template: binding || record.template || null,
        };
    }

    async function saveDraft(guildId, format, doc, assets, meta) {
        if (forcedRemaining > 0) {
            forcedRemaining -= 1;
            // Shaped like the DOMException a full disk produces.
            const error = new Error('The draft could not be saved (simulated quota failure).');
            error.name = 'QuotaExceededError';
            throw error;
        }
        const db = await openDb();
        const assetMap = assets || new Map();
        const transaction = tx(db, [DRAFTS, ASSETS], 'readwrite');
        const done = new Promise((resolve, reject) => {
            transaction.oncomplete = () => resolve();
            transaction.onerror = () => reject(transaction.error || new Error('Draft save failed.'));
            transaction.onabort = () => reject(transaction.error || new Error('Draft save was aborted.'));
        });
        const draftStore = transaction.objectStore(DRAFTS);
        const existing = await requestToPromise(draftStore.get(draftKey(guildId, format)));
        const record = {
            key: draftKey(guildId, format),
            guildId: String(guildId),
            format: format === 'v2' ? 'v2' : 'classic',
            name: (existing && existing.name) || DEFAULT_NAME,
            docId: doc.id,
            updatedAt: new Date().toISOString(),
            doc: JSON.parse(JSON.stringify(doc)),
        };
        if (meta && Object.prototype.hasOwnProperty.call(meta, 'template')) {
            if (meta.template) record.template = meta.template;
        } else if (existing && existing.template) {
            record.template = existing.template;
        }
        draftStore.put(record);
        const assetStore = transaction.objectStore(ASSETS);
        assetMap.forEach((blob, id) => {
            assetStore.put({ id: id, blob: blob, updatedAt: new Date().toISOString() });
        });
        // Drop bytes no attachment references any more.
        const live = new Set();
        (doc.blocks || []).forEach(block => {
            if (block.type === 'attachments') block.files.forEach(f => live.add(f.assetId));
        });
        const keys = await requestToPromise(assetStore.getAllKeys());
        keys.forEach(key => {
            if (!live.has(key)) assetStore.delete(key);
        });
        await done;
        return { updatedAt: new Date().toISOString() };
    }

    // ONE restorable copy of the draft that was on screen before a
    // destructive step (import, template load, Reset, fixture). Same store,
    // separate key, overwritten by the next destructive step.
    async function saveRestore(guildId, format, doc, label) {
        const db = await openDb();
        const transaction = tx(db, [DRAFTS], 'readwrite');
        transaction.objectStore(DRAFTS).put({
            key: draftKey(guildId, format) + ':restore',
            guildId: String(guildId),
            format: format === 'v2' ? 'v2' : 'classic',
            docId: doc.id,
            label: String(label || 'previous draft'),
            updatedAt: new Date().toISOString(),
            doc: JSON.parse(JSON.stringify(doc)),
        });
        await new Promise((resolve, reject) => {
            transaction.oncomplete = resolve;
            transaction.onerror = () => reject(transaction.error || new Error('Restore copy failed.'));
        });
        return { label: String(label || 'previous draft'), updatedAt: new Date().toISOString() };
    }

    async function loadRestore(guildId, format) {
        const db = await openDb();
        const store = tx(db, [DRAFTS], 'readonly').objectStore(DRAFTS);
        const record = await requestToPromise(store.get(draftKey(guildId, format) + ':restore'));
        if (!record || !record.doc) return null;
        return { doc: record.doc, label: record.label, updatedAt: record.updatedAt };
    }

    async function removeRestore(guildId, format) {
        const db = await openDb();
        const transaction = tx(db, [DRAFTS], 'readwrite');
        transaction.objectStore(DRAFTS).delete(draftKey(guildId, format) + ':restore');
        await new Promise((resolve, reject) => {
            transaction.oncomplete = resolve;
            transaction.onerror = () => reject(transaction.error || new Error('Restore delete failed.'));
        });
    }

    // The named template the current draft is saved as. It lives in its own
    // record, so writing it can never race with (or roll back) the document
    // in the draft record next to it.
    function bindingKey(guildId, format) {
        return draftKey(guildId, format) + ':binding';
    }

    async function saveTemplateBinding(guildId, format, template) {
        const db = await openDb();
        const transaction = tx(db, [DRAFTS], 'readwrite');
        const draftStore = transaction.objectStore(DRAFTS);
        if (template) {
            draftStore.put({
                key: bindingKey(guildId, format),
                guildId: String(guildId),
                format: format === 'v2' ? 'v2' : 'classic',
                updatedAt: new Date().toISOString(),
                template: template,
            });
        } else {
            draftStore.delete(bindingKey(guildId, format));
        }
        await new Promise((resolve, reject) => {
            transaction.oncomplete = resolve;
            transaction.onerror = () => reject(transaction.error || new Error('Binding save failed.'));
        });
        return { written: true };
    }

    async function loadTemplateBinding(guildId, format) {
        const db = await openDb();
        const store = tx(db, [DRAFTS], 'readonly').objectStore(DRAFTS);
        const record = await requestToPromise(store.get(bindingKey(guildId, format)));
        return (record && record.template) || null;
    }

    // The row a template had BEFORE the editor replaced it. Kept per template
    // name, on this device, without touching the database schema: the next
    // overwrite replaces it, so there is always exactly one way back.
    function rowKey(guildId, format, name) {
        return draftKey(guildId, format) + ':row:' + String(name || '').toLowerCase();
    }

    async function saveRowBackup(guildId, format, name, row, shape) {
        const db = await openDb();
        const transaction = tx(db, [DRAFTS], 'readwrite');
        const at = new Date().toISOString();
        transaction.objectStore(DRAFTS).put({
            key: rowKey(guildId, format, name),
            guildId: String(guildId),
            format: format === 'v2' ? 'v2' : 'classic',
            name: String(name || '').toLowerCase(),
            shape: shape === 'flat' ? 'flat' : 'wrapped',
            updatedAt: at,
            row: JSON.parse(JSON.stringify(row || {})),
        });
        await new Promise((resolve, reject) => {
            transaction.oncomplete = resolve;
            transaction.onerror = () => reject(transaction.error || new Error('Backup failed.'));
        });
        return { at: at };
    }

    async function loadRowBackup(guildId, format, name) {
        const db = await openDb();
        const store = tx(db, [DRAFTS], 'readonly').objectStore(DRAFTS);
        const record = await requestToPromise(store.get(rowKey(guildId, format, name)));
        if (!record || !record.row) return null;
        return { row: record.row, shape: record.shape || 'wrapped', at: record.updatedAt || null };
    }

    async function removeRowBackup(guildId, format, name) {
        const db = await openDb();
        const transaction = tx(db, [DRAFTS], 'readwrite');
        transaction.objectStore(DRAFTS).delete(rowKey(guildId, format, name));
        await new Promise((resolve, reject) => {
            transaction.oncomplete = resolve;
            transaction.onerror = () => reject(transaction.error || new Error('Backup delete failed.'));
        });
    }

    async function removeDraft(guildId, format) {
        const db = await openDb();
        const transaction = tx(db, [DRAFTS], 'readwrite');
        transaction.objectStore(DRAFTS).delete(draftKey(guildId, format));
        await new Promise((resolve, reject) => {
            transaction.oncomplete = resolve;
            transaction.onerror = () => reject(transaction.error || new Error('Draft delete failed.'));
        });
    }

    root.NeroDraft = {
        loadDraft: loadDraft,
        listDrafts: listDrafts,
        createDraft: createDraft,
        deleteDraftNamed: deleteDraftNamed,
        renameDraft: renameDraft,
        activeId: activeId,
        setActive: setActive,
        saveDraft: saveDraft,
        saveRestore: saveRestore,
        saveTemplateBinding: saveTemplateBinding,
        loadTemplateBinding: loadTemplateBinding,
        saveRowBackup: saveRowBackup,
        loadRowBackup: loadRowBackup,
        removeRowBackup: removeRowBackup,
        loadRestore: loadRestore,
        removeRestore: removeRestore,
        removeDraft: removeDraft,
        draftKey: draftKey,
        forcedFailure: () => forcedRemaining > 0,
    };
})(window);
