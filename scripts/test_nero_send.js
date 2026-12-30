// What the new editor posts to /api/embedbuilder/send for stored templates.
const assert = require('assert');
global.window = global;
require('../dashboard/static/js/embed/nero/editor-doc.js');
require('../dashboard/static/js/embed/nero/editor-legacy.js');
const L = global.NeroLegacy;
const load = row => L.fromLegacy(JSON.parse(JSON.stringify(row)), { guildId: '1' }).doc;
let n = 0;
const test = (name, fn) => { fn(); n++; };

test('flat row is wrapped', () => {
    const p = L.toSendPayload(load({ title: 'Old', description: 'd', color: 255 }));
    assert.strictEqual(p.embeds.length, 1);
    assert.strictEqual(p.embeds[0].title, 'Old');
    assert.ok(!('title' in p), 'embed must not be the message object (nonce goes on the message)');
});
test('/embed_create strings become Discord objects', () => {
    const e = L.toSendPayload(load({ title: 'W', color: 'blurple', footer: 'Nero', author: 'Staff',
        image: 'https://a.test/b.png', thumbnail: 'https://a.test/t.png' })).embeds[0];
    assert.strictEqual(e.color, 0x5865f2);
    assert.deepStrictEqual(e.footer, { text: 'Nero' });
    assert.deepStrictEqual(e.author, { name: 'Staff' });
    assert.deepStrictEqual(e.image, { url: 'https://a.test/b.png' });
    assert.deepStrictEqual(e.thumbnail, { url: 'https://a.test/t.png' });
});
test('saving still keeps the stored shape', () => {
    const row = { title: 'W', color: 'blurple', footer: 'Nero' };
    const doc = load(row);
    L.toSendPayload(doc);
    assert.deepStrictEqual(L.toLegacy(doc), row);
});
console.log(n + ' passed, 0 failed');
