// Browser smoke test for the MVP web UI.
// Usage: BASE_URL=http://127.0.0.1:8099 PLAYWRIGHT_MODULE=/path/to/playwright node tests/browser_smoke_test.cjs
// The target server must use an isolated test database.
const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const BASE_URL = process.env.BASE_URL || 'http://127.0.0.1:8099';
const SHOTS = process.env.SCREENSHOT_DIR || '';
const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGP4z8DAwMDAxMDAwMDAAAANHQEDasKb6QAAAABJRU5ErkJggg==',
  'base64');

async function run() {
  const browser = await chromium.launch({
    args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'],
  });
  const context = await browser.newContext({ viewport: { width: 1200, height: 900 }, permissions: ['camera'] });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', msg => { if (msg.type() === 'error') errors.push(msg.text()); });

  await page.goto(BASE_URL);
  await page.waitForSelector('.empty, .entry');
  const initial = await page.locator('.entry').count();
  const entriesAre = n => page.waitForFunction(count => document.querySelectorAll('.entry').length === count, initial + n);
  const report = `report-${Date.now()}.pdf`;

  // Text + two files (one large enough to need several chunks) become a single entry.
  await page.fill('#content', '第一条：文字和文件');
  const big = Buffer.alloc(700 * 1024, 7);
  await page.setInputFiles('#file-input', [
    { name: 'photo.png', mimeType: 'image/png', buffer: PNG },
    { name: report, mimeType: 'application/pdf', buffer: big },
  ]);
  assert.equal(await page.locator('.draft-file').count(), 2);
  await page.click('#save-button');
  await entriesAre(1);
  const first = page.locator('.entry', { hasText: report });
  await first.locator('.image-tile img').waitFor();
  assert.match(await first.locator('pre').innerText(), /第一条/);
  assert.equal(await first.locator('.attachment-card .file-name').innerText(), report);
  assert.equal(await page.locator('.draft-file').count(), 0);
  assert.equal(await page.inputValue('#content'), '');
  const imgOk = await first.locator('.image-tile img').evaluate(img => img.complete && img.naturalWidth === 2);
  assert.ok(imgOk, 'thumbnail loads from /api/files');
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/desktop.png`, fullPage: true });

  // Image viewer opens from the file block.
  await first.locator('.image-tile button').click();
  await page.waitForSelector('#image-viewer[open]');
  await page.click('#image-viewer-close');

  // Diary template fills the text block and the save button works with Ctrl+Enter.
  await page.click('#diary-button');
  assert.match(await page.inputValue('#content'), /^# 日记｜\d{4}-\d{2}-\d{2} 周./);
  await page.focus('#content');
  await page.keyboard.press('Control+Enter');
  await entriesAre(2);
  assert.equal(await page.locator('.entry pre', { hasText: /^# 日记/ }).count() > 0, true);

  // Pin the text+files entry; it moves to the top.
  const target = first;
  await target.getByRole('button', { name: '置顶这条记忆' }).click();
  await target.getByRole('button', { name: '取消置顶这条记忆' }).waitFor();
  assert.match(await page.locator('.entry').first().innerText(), new RegExp(report));

  // Search covers file names and highlights matches.
  await page.fill('#memory-search', report);
  await page.waitForFunction(() => document.querySelectorAll('.entry').length === 1);
  assert.equal(await page.locator('.search-highlight').first().innerText(), report);
  await page.click('#clear-search');
  await entriesAre(2);

  // Quick camera captures a frame and saves it immediately.
  await page.click('#quick-camera');
  await page.waitForFunction(() => document.querySelector('#camera-preview').videoWidth > 0);
  await page.click('#capture-camera');
  await entriesAre(3);
  const photo = page.locator('.entry', { hasText: 'quick-photo-' }).first();
  assert.match(await photo.locator('.image-tile .file-name').innerText(), /^quick-photo-\d+\.jpg$/);

  // Unpin so reruns start from the same order.
  await target.getByRole('button', { name: '取消置顶这条记忆' }).click();
  await target.getByRole('button', { name: '置顶这条记忆' }).waitFor();

  // Mobile layout has no horizontal scroll.
  await page.setViewportSize({ width: 393, height: 852 });
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  assert.equal(overflow, false);
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/mobile.png`, fullPage: true });

  assert.deepEqual(errors, []);
  await browser.close();
  console.log('browser smoke test OK');
}

run().catch(error => { console.error(error); process.exit(1); });
