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
                if (key.indexOf(prefix) === 0 && key.indexOf(':restore') === -1) {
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

    async function createDraft(guildId, format, name) {
        const db = await openDb();
        const id = 'd' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
        const transaction = tx(db, [DRAFTS], 'readwrite');
        transaction.objectStore(DRAFTS).put({
            key: draftKey(guildId, format, id),
            guildId: String(guildId),
            format: format === 'v2' ? 'v2' : 'classic',
            name: String(name || DEFAULT_NAME).slice(0, 60),
            updatedAt: new Date().toISOString(),
            doc: null,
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
        if (!record || !record.doc) return { doc: null, assets: new Map(), name: record && record.name };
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
        return { doc: record.doc, assets: assets, updatedAt: record.updatedAt, name: record.name || DEFAULT_NAME };
    }

    async function saveDraft(guildId, format, doc, assets) {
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
        draftStore.put({
            key: draftKey(guildId, format),
            guildId: String(guildId),
            format: format === 'v2' ? 'v2' : 'classic',
            name: (existing && existing.name) || DEFAULT_NAME,
            docId: doc.id,
            updatedAt: new Date().toISOString(),
            doc: JSON.parse(JSON.stringify(doc)),
        });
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
        loadRestore: loadRestore,
        removeRestore: removeRestore,
        removeDraft: removeDraft,
        draftKey: draftKey,
        forcedFailure: () => forcedRemaining > 0,
    };
})(window);
