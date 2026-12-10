import playwright from '/tmp/nilive-remediation-browser/node_modules/playwright/index.mjs';

process.env.AWS_EXECUTION_ENV = 'AWS_Lambda_nodejs22.x';
const {default: chromium} = await import('/tmp/nilive-remediation-browser/node_modules/@sparticuz/chromium/build/index.js');
const base = process.env.NILIVE_PROBE_URL || 'http://127.0.0.1:8765';
const browser = await playwright.chromium.launch({
  executablePath: await chromium.executablePath(),
  args: chromium.args,
  headless: true,
});
const page = await browser.newPage();
const errors = [];
page.on('pageerror', error => errors.push(error.stack || String(error)));
// The sandbox has no general internet access. Serve the real jQuery build
// locally (base.html depends on it) and stub optional third-party UI libraries;
// the actual repository templates, dashboard.js and APIs still run.
import {readFileSync} from 'node:fs';
const jquery = readFileSync('/tmp/nilive-remediation-browser/node_modules/jquery/dist/jquery.min.js', 'utf8');
await page.route('https://**/*', route => route.fulfill({
  status: 200, contentType: 'application/javascript', body: '/* offline probe stub */',
}));
// Playwright dispatches the newest matching handler first.
await page.route('https://cdn.jsdelivr.net/npm/jquery@3.7.1/dist/jquery.min.js', route => route.fulfill({
  status: 200, contentType: 'application/javascript', body: jquery,
}));
await page.goto(base + '/__probe/login');
const results = {};
for (const path of ['/trade', '/leveling']) {
  await page.goto(base + '/__probe/currency');
  await page.goto(base + path, {waitUntil: 'domcontentloaded'});
  await page.waitForFunction(() => document.readyState === 'complete');
  await page.waitForTimeout(1200);
  results[path] = await page.evaluate(() => ({
    xss: window.pwned || 0,
    hostileText: document.body.textContent.includes('<img src=x onerror='),
    unicode: document.body.textContent.includes('جوهرة 💎'),
  }));
}
// Natural Unicode/Emoji names must still render exactly, not be stripped or
// double-escaped into visible entities.
await page.goto(base + '/__probe/currency?name=' + encodeURIComponent('جوهرة 💎'));
for (const path of ['/trade', '/leveling']) {
  await page.goto(base + path, {waitUntil: 'domcontentloaded'});
  await page.waitForTimeout(1200);
  results['unicode' + path] = await page.evaluate(() => ({
    xss: window.pwned || 0,
    rendered: document.body.textContent.includes('جوهرة 💎'),
    visibleEntities: document.body.textContent.includes('&lt;img'),
  }));
}
console.log(JSON.stringify({results, errors}, null, 2));
await browser.close();
const all = Object.values(results);
if (all.some(r => (r.xss || 0) !== 0 || r.visibleEntities)
    || Object.entries(results).some(([key, r]) => key.startsWith('unicode') && !r.rendered)
    || Object.entries(results).some(([key, r]) => !key.startsWith('unicode') && !r.hostileText)) {
  process.exit(1);
}
