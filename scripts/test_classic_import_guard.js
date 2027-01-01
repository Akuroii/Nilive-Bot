// The Classic JSON bridge must not report success for input it cannot read.
const fs = require('fs'), path = require('path'), vm = require('vm'), assert = require('assert');
const win = {};
const ctx = { window: win, console, document: { createElement: () => ({}) } };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(__dirname, '../dashboard/static/js/embed-composer.js'), 'utf8'), ctx);
const parse = (win.EmbedComposer || ctx.EmbedComposer).parseMessageJson;
let n = 0;
for (const bad of ['{"foo":1}', '{}', '[]', '{"backups":[{"messages":[]}]}', '{"flags":32768,"components":[{"type":10,"content":"x"}]}']) {
    assert.strictEqual(parse(bad).valid, false, bad); n++;
}
for (const good of ['{"content":"hi"}', '{"embeds":[{"title":"t"}]}', '```json\n{"content":"hi"}\n```']) {
    assert.strictEqual(parse(good).valid, true, good); n++;
}
console.log(n + ' passed');
