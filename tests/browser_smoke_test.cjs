// Browser smoke test for the MVP web UI.
// Usage: BASE_URL=http://127.0.0.1:8099 PLAYWRIGHT_MODULE=/path/to/playwright node tests/browser_smoke_test.cjs
// The target server must use an isolated test database.
const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const BASE_URL = process.env.BASE_URL || 'http://127.0.0.1:8099';
const SHOTS = process.env.SCREENSHOT_DIR || '';
const OWNER_TOKEN = process.env.MEMORY_SMOKE_OWNER_TOKEN;
const ASSISTANT_TOKEN = process.env.MEMORY_SMOKE_ASSISTANT_TOKEN;
const OSS_ORIGIN = process.env.MEMORY_SMOKE_OSS_ORIGIN;
const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGP4z8DAwMDAxMDAwMDAAAANHQEDasKb6QAAAABJRU5ErkJggg==',
  'base64');

async function run() {
  const browser = await chromium.launch({
    channel: process.env.PLAYWRIGHT_CHANNEL || undefined,
    args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'],
  });
  const context = await browser.newContext({ viewport: { width: 1200, height: 900 }, permissions: ['camera'] });
  if (OWNER_TOKEN) {
    await context.addInitScript(token => localStorage.setItem('memory-api-token', token), OWNER_TOKEN);
    await context.addCookies([{ name: 'memory_token', value: OWNER_TOKEN, url: BASE_URL }]);
  }
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', msg => { if (msg.type() === 'error') errors.push(msg.text()); });

  await page.goto(BASE_URL);
  await page.waitForSelector('#latest-history .empty, #latest-history .entry');
  const historyEntries = '.entry:not(.target-entry)';
  const initial = await page.locator(historyEntries).count();
  const entriesAre = n => page.waitForFunction(([selector, count]) => document.querySelectorAll(selector).length === count,
    [historyEntries, initial + n]);
  const report = `report-${Date.now()}.pdf`;

  // Text + two files (one large enough to need several chunks) become a single entry.
  await page.fill('#content', '第一条：文字和文件');
  const big = Buffer.alloc(2500 * 1024, 7);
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
  assert.match(await page.locator(historyEntries).first().innerText(), new RegExp(report));

  // Search covers file names and highlights matches.
  await page.fill('#memory-search', report);
  await page.waitForFunction(selector => document.querySelectorAll(selector).length === 1, historyEntries);
  assert.equal(await page.locator('.search-highlight').first().innerText(), report);
  await page.click('#clear-search');
  await entriesAre(2);

  if (ASSISTANT_TOKEN) {
    const headers = { Authorization: `Bearer ${ASSISTANT_TOKEN}` };
    const match = await context.request.get(`${BASE_URL}/api/documents`, { headers, params: { q: report } });
    assert.equal(match.status(), 200);
    const [record] = (await match.json()).documents;
    const image = record.files.find(file => file.name === 'photo.png');
    const suffix = Date.now();
    const terms = [`房间号${suffix}`, `截图店名${suffix}`, `蓝色招牌${suffix}`];
    const saved = await context.request.put(`${BASE_URL}/api/documents/${record.id}/analysis`, {
      headers,
      data: { versionId: record.versionId, aliases: [terms[0]],
        images: [{ fileId: image.id, ocrText: terms[1], description: terms[2] }] },
    });
    assert.equal(saved.status(), 200, await saved.text());
    for (const term of terms) {
      const result = page.waitForResponse(response => {
        const url = new URL(response.url());
        return url.pathname === '/api/documents' && url.searchParams.get('q') === term
          && url.searchParams.get('section') === 'pinned';
      });
      await page.fill('#memory-search', term);
      assert.equal((await result).status(), 200);
      await page.waitForFunction(([selector, id]) => {
        const entries = document.querySelectorAll(selector);
        return entries.length === 1 && entries[0].dataset.entryId === id;
      }, [historyEntries, record.id]);
      await page.click('#clear-search');
      await entriesAre(2);
    }
  }

  // Quick camera captures a frame and saves it immediately.
  await page.click('#quick-camera');
  await page.waitForFunction(() => document.querySelector('#camera-preview').videoWidth > 0);
  await page.click('#capture-camera');
  await entriesAre(3);
  const photo = page.locator('.entry', { hasText: 'quick-photo-' }).first();
  assert.match(await photo.locator('.image-tile .file-name').innerText(), /^quick-photo-\d+\.jpg$/);

  // Large images are compressed to a 1280 px JPEG unless the image's “原图” box is checked.
  const addNoiseImage = name => page.evaluate(async fileName => {
    const canvas = Object.assign(document.createElement('canvas'), { width: 1600, height: 1200 });
    const context = canvas.getContext('2d');
    const pixels = context.createImageData(canvas.width, canvas.height);
    let seed = 2463534242;
    for (let i = 0; i < pixels.data.length; i += 1) {
      seed ^= seed << 13; seed ^= seed >>> 17; seed ^= seed << 5;
      pixels.data[i] = seed & 255;
    }
    for (let i = 3; i < pixels.data.length; i += 4) pixels.data[i] = 255;
    context.putImageData(pixels, 0, 0);
    const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
    const transfer = new DataTransfer();
    transfer.items.add(new File([blob], fileName, { type: 'image/png' }));
    const input = document.querySelector('#file-input');
    input.files = transfer.files;
    input.dispatchEvent(new Event('change'));
    return blob.size;
  }, name);
  const tileWidth = entry => entry.locator('.image-tile img').evaluate(img =>
    img.complete && img.naturalWidth ? img.naturalWidth
      : new Promise(resolve => img.addEventListener('load', () => resolve(img.naturalWidth), { once: true })));

  const compressedName = `compress-${Date.now()}`;
  const pngSize = await addNoiseImage(`${compressedName}.png`);
  await page.waitForFunction(() => document.querySelector('.draft-file .file-size').textContent.includes('→'));
  await page.click('#save-button');
  await entriesAre(4);
  const compressed = page.locator('.entry', { hasText: compressedName }).first();
  assert.equal(await compressed.locator('.image-tile .file-name').innerText(), `${compressedName}.jpg`);
  assert.equal(await tileWidth(compressed), 1280);

  const originalName = `original-${Date.now()}`;
  await addNoiseImage(`${originalName}.png`);
  await page.locator('.draft-file .original-toggle input').check();
  await page.click('#save-button');
  await entriesAre(5);
  const original = page.locator('.entry', { hasText: originalName }).first();
  assert.equal(await original.locator('.image-tile .file-name').innerText(), `${originalName}.png`);
  assert.equal(await tileWidth(original), 1600);
  assert.ok(pngSize > 1024 * 1024, 'test image spans several chunks');

  // An upload interrupted mid-way survives a reload and resumes from the server's offset.
  const resumeName = `resume-${Date.now()}.png`;
  let patches = 0;
  const cutAfterFirstChunk = route => (route.request().method() === 'PATCH' && ++patches > 1
    ? route.abort('internetdisconnected') : route.continue());
  await page.route('**/api/uploads/*', cutAfterFirstChunk);
  await page.fill('#content', '断点续传');
  const resumeSize = await addNoiseImage(resumeName);
  await page.locator('.draft-file .original-toggle input').check();
  await page.click('#save-button');
  await page.waitForSelector('.toast.error.show', { timeout: 60000 });
  await page.unroute('**/api/uploads/*', cutAfterFirstChunk);
  await page.reload();
  await page.waitForSelector('.draft-file');
  assert.equal(await page.inputValue('#content'), '断点续传');
  let resumedPatches = 0;
  page.on('request', req => { if (req.method() === 'PATCH' && req.url().includes('/api/uploads/')) resumedPatches += 1; });
  await page.click('#save-button');
  await entriesAre(6);
  assert.equal(resumedPatches, Math.ceil(resumeSize / (1024 * 1024)) - 1,
    'only the remaining chunks are sent after reload');
  assert.equal(await page.locator('.draft-file').count(), 0);

  if (OSS_ORIGIN) {
    // Lose the completion request after the OSS PUT, then resume the same draft.
    const ossName = `oss-resume-${Date.now()}.pdf`;
    let puts = 0;
    const seen = req => { if (req.method() === 'PUT' && new URL(req.url()).origin === OSS_ORIGIN) puts += 1; };
    page.on('request', seen);
    const cutCompletion = route => route.request().method() === 'POST'
      ? route.abort('internetdisconnected') : route.continue();
    await page.route('**/api/uploads/*/complete', cutCompletion);
    await page.setInputFiles('#file-input', [{ name: ossName, mimeType: 'application/pdf', buffer: Buffer.from('pdf') }]);
    await page.click('#save-button');
    await page.waitForSelector('.toast.error.show');
    assert.equal(puts, 1, 'file went directly to OSS');
    await page.unroute('**/api/uploads/*/complete', cutCompletion);
    await page.reload();
    await page.waitForSelector('.draft-file');
    await page.click('#save-button');
    await page.locator('.entry', { hasText: ossName }).waitFor();
    assert.equal(puts, 1, 'reload confirms the existing object without sending its bytes again');
    assert.equal(await page.locator('.draft-file').count(), 0);
    page.off('request', seen);
  }
  const expectedNetworkError = /Failed to load resource|ERR_INTERNET_DISCONNECTED/;
  errors.splice(0, errors.length, ...errors.filter(message => !expectedNetworkError.test(message)));

  // Unpin so reruns start from the same order.
  await target.getByRole('button', { name: '取消置顶这条记忆' }).click();
  await target.getByRole('button', { name: '置顶这条记忆' }).waitFor();

  // Mobile layout has no horizontal scroll.
  await page.setViewportSize({ width: 393, height: 852 });
  if (OWNER_TOKEN && ASSISTANT_TOKEN) {
    const owner = { Authorization: `Bearer ${OWNER_TOKEN}` };
    const assistant = { Authorization: `Bearer ${ASSISTANT_TOKEN}` };
    const firstQuestion = '这串数字记录的是什么？';
    const secondQuestion = '这条速记需要解释吗？';
    for (const [question, options] of [[firstQuestion, ['房间号', '订单号', '日期', '其他']], [secondQuestion, []]]) {
      const record = await context.request.post(`${BASE_URL}/api/ingest`, {
        headers: owner, data: { content: question },
      });
      assert.equal(record.status(), 201, await record.text());
      const doc = (await record.json()).document;
      const created = await context.request.post(`${BASE_URL}/api/assistant/questions`, {
        headers: assistant, data: { documentId: doc.id, versionId: doc.versionId, question, options },
      });
      assert.equal(created.status(), 200, await created.text());
    }

    await page.reload();
    const firstCard = page.locator('.question-card', { hasText: firstQuestion });
    const secondCard = page.locator('.question-card', { hasText: secondQuestion });
    await firstCard.locator('summary').click();
    await firstCard.getByRole('button', { name: '稍后再答' }).click();
    await firstCard.waitFor({ state: 'detached' });
    await secondCard.locator('summary').click();
    await secondCard.getByRole('button', { name: '跳过', exact: true }).click();
    await secondCard.waitFor({ state: 'detached' });

    await page.reload();
    await firstCard.locator('summary').click();
    await page.setViewportSize({ width: 320, height: 852 });
    assert.equal(await firstCard.locator('select option').count(), 5);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false);
    await firstCard.getByLabel('可选回答').selectOption('房间号');
    await firstCard.getByLabel('自由输入回答').fill('是酒店房间号');
    await firstCard.getByRole('button', { name: '提交回答' }).click();
    await firstCard.waitFor({ state: 'detached' });
    await page.reload();
    await page.waitForSelector('#latest-history .empty, #latest-history .entry');
    assert.equal(await page.locator('.question-card').count(), 0);
    const pending = await context.request.get(`${BASE_URL}/api/assistant/answers`, { headers: assistant });
    const answer = (await pending.json()).answers.find(item => item.question === firstQuestion);
    assert.deepEqual(answer.answer, { text: '是酒店房间号', option: '房间号' });
    assert.ok(!(await context.request.get(`${BASE_URL}/api/questions`, { headers: owner }).then(r => r.json()))
      .questions.some(item => item.question === firstQuestion || item.question === secondQuestion));
    await page.setViewportSize({ width: 393, height: 852 });

    const calendar = await context.request.get(`${BASE_URL}/api/target-timeline`, { headers: owner });
    assert.equal(calendar.status(), 200);
    const { today } = await calendar.json();
    const planned = `夜间整理的酒店记录 ${Date.now()}`;
    const saved = await context.request.post(`${BASE_URL}/api/ingest`, { headers: owner, data: { content: planned } });
    assert.equal(saved.status(), 201, await saved.text());
    const doc = (await saved.json()).document;
    const scheduled = await context.request.put(`${BASE_URL}/api/documents/${doc.id}/target-time`, {
      headers: assistant, data: { versionId: doc.versionId, targetTime: { precision: 'hour', value: `${today}T20` } },
    });
    assert.equal(scheduled.status(), 200, await scheduled.text());

    await page.reload();
    const goal = page.locator('.target-entry', { hasText: planned });
    await goal.waitFor();
    assert.equal(await goal.locator('.target-badge').textContent(), `${today} 20:00`);
    assert.equal(await page.inputValue('#target-date'), today);
    await page.click('#target-next');
    await goal.waitFor({ state: 'detached' });
    await page.waitForSelector('#target-history .empty');
    await page.click('#target-prev');
    await goal.waitFor();
    await page.fill('#target-date', '2030-01-01');
    await goal.waitFor({ state: 'detached' });
    await page.waitForSelector('#target-history .empty');
    await page.click('#target-today');
    await goal.waitFor();
    for (const width of [320, 393, 432]) {
      await page.setViewportSize({ width, height: 852 });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false);
    }
    await page.setViewportSize({ width: 393, height: 852 });
  }
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  assert.equal(overflow, false);
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/mobile.png`, fullPage: true });

  assert.deepEqual(errors, []);
  await browser.close();
  console.log('browser smoke test OK');
}

run().catch(error => { console.error(error); process.exit(1); });
