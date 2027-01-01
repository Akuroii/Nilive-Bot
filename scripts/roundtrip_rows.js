#!/usr/bin/env node
/* ═══════════════════════════════════════════════════════════════
   Nero message editor — round-trip one dump of `embed_templates`
   rows through the editor's own bridge and report every difference.

   Input (stdin or a file path): a JSON array of
       { "guild_id": "...", "name": "...", "data": "<row JSON text>" }
   which is exactly what scripts/audit_template_roundtrip.py writes.

   Output (stdout): one line per row, then one line per difference.
       --json   machine-readable report instead

   This program READS its input and writes nothing else. It never
   touches the database; the Python wrapper hands it a throwaway copy.

   Run:  node scripts/roundtrip_rows.js rows.json
   ═══════════════════════════════════════════════════════════════ */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const args = process.argv.slice(2);
const asJson = args.indexOf('--json') !== -1;
const file = args.filter(a => a.indexOf('--') !== 0)[0];

const ROOT = path.join(__dirname, '..');
const DOC_PATH = path.join(ROOT, 'dashboard', 'static', 'js', 'embed', 'nero', 'editor-doc.js');
const LEGACY_PATH = path.join(ROOT, 'dashboard', 'static', 'js', 'embed', 'nero', 'editor-legacy.js');

const sandbox = { window: {}, console: console, JSON: JSON, Math: Math, String: String, Number: Number };
sandbox.window.window = sandbox.window;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(DOC_PATH, 'utf8'), sandbox, { filename: DOC_PATH });
vm.runInContext(fs.readFileSync(LEGACY_PATH, 'utf8'), sandbox, { filename: LEGACY_PATH });
const L = sandbox.window.NeroLegacy;
if (!L || !L.diffLegacy) {
    console.error('editor-legacy.js did not expose diffLegacy; nothing to report.');
    process.exit(2);
}

const text = file ? fs.readFileSync(file, 'utf8') : fs.readFileSync(0, 'utf8');
let rows;
try {
    rows = JSON.parse(text);
} catch (error) {
    console.error('Input is not valid JSON.');
    process.exit(2);
}
if (!Array.isArray(rows)) {
    console.error('Input must be a JSON array of rows.');
    process.exit(2);
}

const report = [];
rows.forEach((entry, index) => {
    const result = {
        index: index,
        guild_id: entry && entry.guild_id !== undefined ? String(entry.guild_id) : '',
        name: entry && entry.name ? String(entry.name) : '',
        bytes: entry && typeof entry.data === 'string' ? entry.data.length : 0,
        shape: 'wrapped',
        ok: false,
        differences: null,
        blocked: 0,
        kept: 0,
        error: null,
    };
    const label = 'row ' + String(index + 1).padStart(3) + '  guild ' + (result.guild_id || '?') +
        '  “' + result.name + '”  ' + (result.bytes / 1024).toFixed(1) + ' KB';

    let stored;
    try {
        stored = typeof entry.data === 'string' ? JSON.parse(entry.data) : entry.data;
    } catch (error) {
        result.error = 'the row is not valid JSON';
        report.push({ label: label, result: result });
        return;
    }
    if (!stored || typeof stored !== 'object' || Array.isArray(stored)) {
        result.error = 'the row is not an object';
        report.push({ label: label, result: result });
        return;
    }

    // What the GET route hands the editor: bare embed rows are wrapped.
    const flat = !('embeds' in stored) && !('content' in stored);
    result.shape = flat ? 'flat' : 'wrapped';
    const wrapped = flat ? { content: '', embeds: [stored] } : stored;

    const loaded = L.fromLegacy(wrapped, { guildId: result.guild_id, row: stored, shape: result.shape });
    if (!loaded.doc) {
        result.error = 'the editor could not read the row';
        report.push({ label: label, result: result });
        return;
    }
    const out = L.toLegacy(loaded.doc);
    // Counts only: the report must never carry what a template says.
    const counts = { removed: 0, changed: 0, added: 0 };
    L.diffLegacy(stored, out).forEach(diff => {
        counts[diff.kind === 'removed' || diff.kind === 'added' ? diff.kind : 'changed'] += 1;
    });
    result.differences = counts;
    result.blocked = (loaded.report.unmapped || []).filter(u => u.blocking).length;
    result.kept = (loaded.report.kept || []).length;
    result.ok = !counts.removed && !counts.changed && !counts.added && !result.blocked;
    report.push({ label: label, result: result });
});

if (asJson) {
    process.stdout.write(JSON.stringify({
        rows: report.length,
        ok: report.filter(r => r.result.ok).length,
        failed: report.filter(r => !r.result.ok).length,
        report: report.map(r => Object.assign({}, r.result)),
    }, null, 2) + '\n');
    process.exit(0);
}

let failed = 0;
report.forEach(item => {
    const r = item.result;
    if (r.error) {
        failed += 1;
        console.log(item.label + '  EMPTY  ' + r.shape + '  ' + r.error);
        return;
    }
    if (r.ok) {
        console.log(item.label + '  ok  ' + r.shape + (r.kept ? '  (' + r.kept + ' kept value(s))' : ''));
        return;
    }
    failed += 1;
    const d = r.differences;
    console.log(item.label + '  DIFF  ' + r.shape + '  (' + d.removed + ' removed, ' + d.changed +
        ' changed, ' + d.added + ' added, ' + r.blocked + ' blocking)');
});
console.log('');
console.log(report.length + ' row(s) checked, ' + (report.length - failed) + ' survive, ' + failed + ' would change');
