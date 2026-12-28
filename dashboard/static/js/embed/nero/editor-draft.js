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

    function draftKey(guildId, format) {
        return String(guildId) + ':' + (format === 'v2' ? 'v2' : 'classic');
    }

    async function loadDraft(guildId, format) {
        const db = await openDb();
        const store = tx(db, [DRAFTS], 'readonly').objectStore(DRAFTS);
        const record = await requestToPromise(store.get(draftKey(guildId, format)));
        if (!record || !record.doc) return { doc: null, assets: new Map() };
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
        return { doc: record.doc, assets: assets, updatedAt: record.updatedAt };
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
        draftStore.put({
            key: draftKey(guildId, format),
            guildId: String(guildId),
            format: format === 'v2' ? 'v2' : 'classic',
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
        saveDraft: saveDraft,
        saveRestore: saveRestore,
        loadRestore: loadRestore,
        removeRestore: removeRestore,
        removeDraft: removeDraft,
        draftKey: draftKey,
        forcedFailure: () => forcedRemaining > 0,
    };
})(window);
