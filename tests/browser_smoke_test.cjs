// Writes records. Run only against the isolated fixture described in README.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const BASE = process.env.BASE_URL;
const FIXTURE = process.env.MEMORY_SMOKE_FIXTURE_DIR;
const OWNER = process.env.MEMORY_SMOKE_OWNER_TOKEN;
const ASSISTANT = process.env.MEMORY_SMOKE_ASSISTANT_TOKEN;
const SHOTS = process.env.SCREENSHOT_DIR;
const OSS_ONLY = process.env.MEMORY_SMOKE_OSS_ONLY === '1';
const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGP4z8DAwMDAxMDAwMDAAAANHQEDasKb6QAAAABJRU5ErkJggg==',
  'base64');

assert.ok(BASE && FIXTURE && OWNER && ASSISTANT, 'Set the isolated URL, fixture directory and test credentials');
assert.ok(['127.0.0.1', 'localhost'].includes(new URL(BASE).hostname), 'Use a loopback-only fixture');
assert.equal(fs.readFileSync(path.join(FIXTURE, 'shell-version'), 'utf8').trim(), 'current');

const file = (name, mimeType, buffer) => ({ name, mimeType, buffer });
const shellMode = mode => fs.writeFileSync(path.join(FIXTURE, 'shell-version'), mode);

async function api(context, endpoint, { method = 'GET', assistant = false, data } = {}) {
  const response = await context.request.fetch(BASE + endpoint, {
    method, data, headers: { Authorization: `Bearer ${assistant ? ASSISTANT : OWNER}` },
  });
  assert.ok(response.ok(), `${method} ${endpoint}: ${response.status()} ${await response.text()}`);
  return response.json();
}

async function prepare(browser, viewport = { width: 1200, height: 900 }, serviceWorkers = 'allow') {
  const context = await browser.newContext({ viewport, serviceWorkers, permissions: ['camera'], timezoneId: 'America/Los_Angeles' });
  const health = await context.request.get(BASE + '/health');
  assert.equal(health.headers()['x-memory-browser-fixture'], fs.readFileSync(path.join(FIXTURE, 'fixture-id'), 'utf8'),
    'Browser writes must target the fixture in MEMORY_SMOKE_FIXTURE_DIR');
  await context.addInitScript(token => localStorage.setItem('memory-api-token', token), OWNER);
  await context.addCookies([{ name: 'memory_token', value: OWNER, url: BASE }]);
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  return { context, page, errors };
}

const nav = (page, label) => page.getByRole('navigation', { name: '主导航' }).getByRole('link', { name: label, exact: true });
const button = (page, name) => page.getByRole('button', { name, exact: true });
const memoryView = (page, name) => button(page.getByRole('group', { name: '回忆视图' }), name);
const heading = (page, name) => page.getByRole('heading', { name, exact: true });
const editor = page => page.locator('#content');
const entry = (page, text) => page.locator('.memory-list .entry', { hasText: text });
const current = async (page, label) => assert.equal(await nav(page, label).getAttribute('aria-current'), 'page');
const waitDraft = (page, text) => page.waitForFunction(value => document.querySelector('#content')?.value === value, text);
const openAllMemories = async page => {
  await nav(page, '回忆').click();
  await memoryView(page, '全部').click();
};
const clickMemory = async (page, text) => {
  await openAllMemories(page);
  await entry(page, text).waitFor();
};
const shot = (page, name) => SHOTS && page.screenshot({ path: path.join(SHOTS, name), animations: 'disabled' });

async function checkWidth(page, width, height) {
  await page.setViewportSize({ width, height });
  const metrics = await page.evaluate(() => {
    const nav = document.querySelector('.site-nav');
    const content = document.querySelector('#content');
    return {
      width: document.documentElement.scrollWidth,
      position: getComputedStyle(nav).position,
      bottom: nav.getBoundingClientRect().bottom,
      contentBottom: content.getBoundingClientRect().bottom,
      inputFont: getComputedStyle(content).fontSize,
    };
  });
  assert.equal(metrics.width, width);
  assert.equal(metrics.position, width <= 650 ? 'fixed' : 'static');
  if (width <= 650) assert.equal(metrics.bottom, height);
  assert.ok(metrics.contentBottom < height);
  assert.equal(metrics.inputFont, '16px');
}

async function addNoiseImage(page, name) {
  return page.evaluate(async name => {
    const canvas = Object.assign(document.createElement('canvas'), { width: 1600, height: 1200 });
    const ctx = canvas.getContext('2d');
    const pixels = ctx.createImageData(canvas.width, canvas.height);
    let seed = 2463534242;
    for (let i = 0; i < pixels.data.length; i += 4) {
      seed ^= seed << 13;
      seed ^= seed >>> 17;
      seed ^= seed << 5;
      pixels.data[i] = seed & 255;
      pixels.data[i + 1] = (seed >>> 8) & 255;
      pixels.data[i + 2] = (seed >>> 16) & 255;
      pixels.data[i + 3] = 255;
    }
    ctx.putImageData(pixels, 0, 0);
    const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
    const transfer = new DataTransfer();
    transfer.items.add(new File([blob], name, { type: 'image/png' }));
    const input = document.querySelector('#file-input');
    input.files = transfer.files;
    input.dispatchEvent(new Event('change', { bubbles: true }));
    return blob.size;
  }, name);
}

async function attachmentsAndMemory(page, context) {
  await page.goto(BASE);
  await heading(page, '记录此刻').waitFor();
  await current(page, '记录');
  assert.deepEqual(await page.locator('.site-nav a span').allTextContents(), ['回忆', '助理', '记录', '目标', '设置']);
  assert.equal(await heading(page, '回忆').isVisible(), false);
  await checkWidth(page, 320, 700);
  await checkWidth(page, 393, 852);
  await shot(page, 'mobile-record.png');
  await checkWidth(page, 432, 960);
  await checkWidth(page, 1200, 900);
  await shot(page, 'desktop-record.png');

  const report = `report-${Date.now()}.pdf`;
  const originalText = '第一条：文字、附件和版本';
  await editor(page).fill(originalText);
  await page.locator('#file-input').setInputFiles([
    file('photo.png', 'image/png', PNG),
    file('scan.heic', 'application/octet-stream', Buffer.alloc(64)),
    file(report, 'application/pdf', Buffer.alloc(2500 * 1024, 7)),
  ]);
  const drafts = page.getByRole('list', { name: '待保存的文件' });
  await drafts.getByText(report, { exact: true }).waitFor();
  await drafts.getByText('图片', { exact: true }).waitFor();
  assert.equal(await drafts.getByText('photo.png', { exact: true }).count(), 0);
  assert.equal(await drafts.getByText('scan.heic', { exact: true }).count(), 0);
  await nav(page, '回忆').focus();
  const pinnedRead = page.waitForRequest(r => new URL(r.url()).pathname === '/api/documents');
  await page.keyboard.press('Enter');
  await current(page, '回忆');
  assert.deepEqual(Object.fromEntries(new URL((await pinnedRead).url()).searchParams),
    { section: 'pinned', q: '', order: 'revised' });
  await heading(page, '回忆').waitFor();
  assert.equal(await memoryView(page, '置顶').getAttribute('aria-pressed'), 'true');
  await page.getByText('还没有置顶记忆', { exact: true }).waitFor();
  await page.goBack();
  await current(page, '记录');
  assert.equal(await editor(page).inputValue(), originalText);
  assert.equal(await page.locator('.draft-file').count(), 3);
  await page.goForward();
  await current(page, '回忆');
  await nav(page, '记录').click();
  await button(page, '记录').click();
  await waitDraft(page, '');
  await current(page, '记录');

  await clickMemory(page, report);
  const first = entry(page, report);
  await first.locator('img').waitFor();
  await first.getByText('图片', { exact: true }).waitFor();
  assert.equal(await first.getByText('photo.png', { exact: true }).count(), 0);
  assert.equal(await first.getByText('scan.heic', { exact: true }).count(), 0);
  await page.waitForFunction(() => document.querySelector('.image-tile img').naturalWidth === 2);
  await first.getByRole('button', { name: '查看大图：photo.png' }).click();
  const viewer = page.getByRole('dialog', { name: '图片预览' });
  await viewer.getByRole('button', { name: '放大图片' }).click();
  assert.equal(await viewer.getByText('photo.png', { exact: true }).count(), 0);
  await page.keyboard.press('Escape');
  await viewer.waitFor({ state: 'hidden' });
  const imageDownload = page.waitForEvent('download');
  await first.locator('.image-tile').getByRole('link', { name: '下载' }).click();
  assert.equal((await imageDownload).suggestedFilename(), 'photo.png');
  const download = page.waitForEvent('download');
  await first.locator('.attachment-card', { hasText: report }).getByRole('link', { name: '下载' }).click();
  assert.equal((await download).suggestedFilename(), report);

  await nav(page, '记录').click();
  await button(page, '日记模板').click();
  assert.match(await editor(page).inputValue(), /^# 日记｜\d{4}-\d{2}-\d{2} 周./);
  await page.keyboard.press('Control+Enter');
  await waitDraft(page, '');
  await clickMemory(page, '# 日记｜');
  await first.getByRole('button', { name: '置顶这条记忆' }).click();
  await first.getByRole('button', { name: '取消置顶这条记忆' }).waitFor();
  const listReads = [];
  const countLists = request => {
    const url = new URL(request.url());
    if (url.pathname === '/api/documents') listReads.push(Object.fromEntries(url.searchParams));
  };
  page.on('request', countLists);
  await nav(page, '助理').click();
  await heading(page, '助理').waitFor();
  assert.equal(await page.locator('.memory-list').count(), 0);
  assert.deepEqual(listReads, [], 'assistant does not load memory lists');
  await nav(page, '回忆').click();
  const pinned = memoryView(page, '置顶');
  const all = memoryView(page, '全部');
  for (const view of [pinned, all, pinned]) {
    await view.click();
    await current(page, '回忆');
    assert.equal(await view.getAttribute('aria-pressed'), 'true');
    await first.waitFor();
    assert.equal(await page.locator('.memory-list').getAttribute('aria-busy'), 'false');
  }
  assert.deepEqual(listReads, [{ section: 'pinned', q: '', order: 'revised' }]);
  page.off('request', countLists);
  await checkWidth(page, 320, 700);
  await checkWidth(page, 393, 852);
  await shot(page, 'mobile-recall.png');
  await all.click();
  assert.equal(new URL(page.url()).searchParams.get('page'), 'memory');
  assert.match(await page.locator('.memory-list .entry').first().innerText(), /日记/, 'all sorts by revision, including pinned');
  await shot(page, 'mobile-recall-all.png');
  await page.goBack();
  await current(page, '回忆');
  assert.equal(await pinned.getAttribute('aria-pressed'), 'true');
  await checkWidth(page, 1200, 900);
  await first.waitFor();
  assert.equal(await page.locator('.memory-list .entry').count(), 1);
  const docId = await first.getAttribute('data-entry-id');
  const { document: doc } = await api(context, `/api/documents/${docId}`);
  const image = doc.files.find(item => item.name === 'photo.png');
  await api(context, `/api/documents/${docId}/analysis`, { method: 'PUT', assistant: true, data: {
    versionId: doc.versionId, aliases: ['房间号别名'], images: [{ fileId: image.id, ocrText: 'Blue Harbor Café' }],
  } });
  const search = page.getByRole('searchbox', { name: '搜索记忆' });
  const imageSearch = page.waitForResponse(response => new URL(response.url()).searchParams.get('q') === 'photo.png');
  await search.fill('photo.png');
  assert.deepEqual((await (await imageSearch).json()).documents.map(doc => doc.id), [docId]);
  for (const term of [report, originalText, '房间号别名', 'Harbor']) {
    await search.fill(term);
    await first.locator('mark').filter({ hasText: term }).waitFor();
  }
  await nav(page, '目标').click();
  await current(page, '目标');
  await page.goBack();
  assert.equal(await search.inputValue(), 'Harbor');
  await all.click();
  assert.equal(await search.inputValue(), '');
  await pinned.click();
  assert.equal(await search.inputValue(), 'Harbor');
  listReads.length = 0;
  page.on('request', countLists);
  await button(page, '清除').click();
  await first.getByText(originalText, { exact: true }).waitFor();
  await all.click();
  await entry(page, '# 日记｜').waitFor();
  await pinned.click();
  await first.waitFor();
  page.off('request', countLists);
  assert.deepEqual(listReads, [], 'clearing search restores both unfiltered pages without fetching');
  assert.equal(await first.getByRole('button', { name: '历史版本' }).count(), 0);
  await first.getByRole('button', { name: '编辑', exact: true }).click();
  await page.getByRole('textbox', { name: '记忆文字' }).fill('第一条的第二版');
  await button(page, '保存修改').click();
  await first.getByText('第一条的第二版', { exact: true }).waitFor();
  const historyButton = first.getByRole('button', { name: '历史版本' });
  const history = page.getByRole('dialog', { name: '历史版本' });
  await historyButton.click();
  await history.getByText(originalText, { exact: true }).waitFor();
  assert.equal(await history.getByText('第 2 版 · 当前', { exact: true }).count(), 1);
  assert.equal(await history.getByText('photo.png', { exact: true }).count(), 0);
  await page.keyboard.press('Escape');
  await first.getByRole('button', { name: '编辑', exact: true }).click();
  await page.getByRole('textbox', { name: '记忆文字' }).fill('第一条的新版本');
  await button(page, '保存修改').click();
  await historyButton.click();
  await history.getByText('第 3 版 · 当前', { exact: true }).waitFor();
  await page.keyboard.press('Escape');
  await all.click();
  await first.waitFor();
  await shot(page, 'desktop-memory.png');

  await nav(page, '记录').click();
  await button(page, '快速拍照上传').click();
  await button(page, '拍照并上传').click();
  await page.getByText('快速照片已上传', { exact: true }).waitFor();
  await openAllMemories(page);
  await page.locator('.memory-list').getByRole('button', { name: /^查看大图：quick-photo-/ }).waitFor();

  await nav(page, '记录').click();
  await addNoiseImage(page, 'compress.png');
  await page.locator('.draft-file .file-size').getByText(/→/).waitFor();
  await button(page, '记录').click();
  await page.locator('.draft-file').waitFor({ state: 'hidden' });
  await openAllMemories(page);
  await page.waitForFunction(() => document.querySelector('[aria-label="查看大图：compress.jpg"] img')?.naturalWidth === 1280);

  await nav(page, '记录').click();
  const size = await addNoiseImage(page, 'resume.png');
  await page.locator('.draft-file').getByRole('checkbox', { name: '原图' }).check();
  await editor(page).fill('断点续传');
  let chunks = 0;
  const interrupted = route => route.request().method() === 'PATCH' && ++chunks > 1
    ? route.abort('internetdisconnected') : route.continue();
  await page.route('**/api/uploads/*', interrupted);
  await button(page, '记录').click();
  await page.getByText(/网络不稳定，上传已暂停/).waitFor({ timeout: 45000 });
  await page.unroute('**/api/uploads/*', interrupted);
  await page.reload();
  await waitDraft(page, '断点续传');
  await page.locator('.draft-file').waitFor();
  let resumed = 0;
  page.on('request', request => { if (request.method() === 'PATCH' && request.url().includes('/api/uploads/')) resumed++; });
  await button(page, '记录').click();
  await page.locator('.draft-file').waitFor({ state: 'hidden' });
  assert.equal(resumed, Math.ceil(size / (1024 * 1024)) - 1);
  await clickMemory(page, '断点续传');
  await page.waitForFunction(() => document.querySelector('[aria-label="查看大图：resume.png"] img')?.naturalWidth === 1600);
  return docId;
}

function isoWeek(monday) {
  const thursday = new Date(monday + 'T12:00:00Z');
  thursday.setUTCDate(thursday.getUTCDate() + 3);
  const year = thursday.getUTCFullYear();
  const number = Math.ceil(((thursday - new Date(Date.UTC(year, 0, 1, 12))) / 86400000 + 1) / 7);
  return `${year}-W${String(number).padStart(2, '0')}`;
}

async function postponeGoals(page, context, nextMonday) {
  const date = offset => {
    const day = new Date(nextMonday + 'T12:00:00Z');
    day.setUTCDate(day.getUTCDate() + offset);
    return day.toISOString().slice(0, 10);
  };
  const daily = page.locator('.goal-entry', { hasText: '每日项目' });
  const meeting = page.locator('.goal-entry', { hasText: '日历会议' });
  const dialog = page.getByRole('dialog', { name: '目标延期' });
  const viewport = page.viewportSize();
  await page.setViewportSize({ width: 320, height: 700 });
  const pathFor = async card => `/api/documents/${await card.getAttribute('data-entry-id')}/target-time`;
  const meetingPath = await pathFor(meeting);
  const original = await api(context, meetingPath);
  const buttons = page.locator('.goal-entry', { hasText: '整周项目' }).locator('footer button');
  const rows = await buttons.evaluateAll(items => new Set(items.map(item => item.offsetTop)).size);
  assert.equal(rows, 1, 'all goal actions fit on one row on a narrow phone');
  await button(meeting, '延期').click();
  assert.equal(await button(dialog, '分钟').getAttribute('aria-pressed'), 'true');
  await button(dialog, '天').click();
  await dialog.locator('input[type=date]').fill(original.targetTime.value.slice(0, 10));
  assert.equal(await button(dialog, '确认延期').isDisabled(), true);
  await dialog.locator('input[type=date]').fill(date(1));
  await page.route(BASE + meetingPath, route => route.fulfill({
    status: 503, json: { error: '数据库暂时无法连接，请稍后重试' },
  }), { times: 1 });
  await button(dialog, '确认延期').click();
  await dialog.getByRole('alert').filter({ hasText: '数据库暂时无法连接' }).waitFor();
  assert.equal(await dialog.locator('input[type=date]').inputValue(), date(1));
  await button(dialog, '取消').click();
  await dialog.waitFor({ state: 'hidden' });
  assert.deepEqual(await api(context, meetingPath), original);

  async function move(card, unit, input, targetTime) {
    const path = await pathFor(card);
    const { versionId, targetTime: baseTargetTime } = await api(context, path);
    await button(card, '延期').click();
    await button(dialog, unit).click();
    await dialog.locator(unit === '月' ? 'input[type=month]' : 'input[type=date]').fill(input);
    if (unit === '小时') {
      await dialog.locator('select').selectOption('15');
      await shot(page, 'mobile-postpone.png');
    }
    assert.ok(await dialog.evaluate(node => node.scrollWidth <= node.clientWidth), unit);
    const saved = page.waitForResponse(r => r.url() === BASE + path && r.request().method() === 'PATCH');
    await button(dialog, '确认延期').click();
    const response = await saved;
    assert.equal(response.status(), 200, await response.text());
    assert.deepEqual(response.request().postDataJSON(), { versionId, baseTargetTime, targetTime });
    await dialog.waitFor({ state: 'hidden' });
    await page.locator('.toast', { hasText: '已延期到' }).waitFor();
    assert.deepEqual(await api(context, path), { versionId, targetTimeAnalyzed: true, targetTime });
  }

  await move(daily, '周', date(4), { precision: 'week', value: isoWeek(nextMonday) });
  await daily.waitFor({ state: 'detached' });
  await move(meeting, '天', date(1), { precision: 'day', value: date(1) });
  await meeting.waitFor({ state: 'detached' });
  await button(page, '下一周').click();
  await heading(page, '整周目标').locator('..').getByText('每日项目', { exact: true }).waitFor();
  const agenda = day => page.locator(`#agenda-${day}`).locator('..');
  await agenda(date(1)).getByText('日历会议', { exact: true }).waitFor();
  assert.equal(await meeting.locator('.hour').count(), 0);
  await move(meeting, '小时', date(2), { precision: 'hour', value: date(2) + 'T15' });
  await agenda(date(2)).getByText('15:00', { exact: true }).waitFor();
  assert.equal(await page.locator('.calendar-day .has-goal').count(), 1);
  await button(page, date(2) + '，有目标').waitFor();
  const month = date(40).slice(0, 7);
  await move(meeting, '月', month, { precision: 'month', value: month });
  await meeting.waitFor({ state: 'detached' });
  assert.equal(await page.locator('.calendar-day .has-goal').count(), 0);
  await button(page, '回到今天').click();
  await page.locator('.calendar-day[aria-current="date"]').waitFor();
  assert.equal(await daily.count() + await meeting.count(), 0);
  await page.setViewportSize(viewport);
}

async function questionsAndGoals(page, context, entryId) {
  const report = (await api(context, `/api/documents/${entryId}`)).document;
  const old = await api(context, '/api/assistant/questions', { method: 'POST', assistant: true, data: {
    documentId: report.id, versionId: report.versionId, question: '旧版本中的附件是发票还是收据？', options: [],
  } });
  await api(context, `/api/documents/${report.id}/versions`, { method: 'POST', data: {
    baseVersionId: report.versionId, content: '当前版正文，和问题无关',
  } });
  const questions = [old.question];
  for (let i = 1; i <= 20; i++) {
    const { document } = await api(context, '/api/ingest', { method: 'POST', data: { content: `待整理正文 ${i}` } });
    const { question } = await api(context, '/api/assistant/questions', { method: 'POST', assistant: true, data: {
      documentId: document.id, versionId: document.versionId, question: `测试问题 ${i}`, options: ['甲', '乙'],
    } });
    questions.push(question);
  }
  const order = [...questions].sort((a, b) => b.id.localeCompare(a.id));
  const warm = page.waitForResponse(r => r.url() === BASE + '/api/target-timeline/week' && r.ok());
  await page.goto(BASE);
  await heading(page, order[0].question).waitFor();
  const answer = page.getByRole('textbox', { name: /补充文字/ });
  await answer.fill('来回翻题时保留这段文字');
  const radio = page.getByRole('radio', { name: '甲' });
  await radio.focus();
  await page.keyboard.press('Space');
  await page.keyboard.press('ArrowRight');
  assert.equal(await page.getByRole('radio', { name: '乙' }).isChecked(), true);
  await button(page, '下一题').click();
  await heading(page, order[1].question).waitFor();
  assert.equal(await answer.inputValue(), '');
  await button(page, '上一题').click();
  assert.equal(await answer.inputValue(), '来回翻题时保留这段文字');
  assert.equal(await page.getByRole('radio', { name: '乙' }).isChecked(), true);
  await warm;
  const weekReads = [];
  const countHome = request => {
    if (request.url() === BASE + '/api/target-timeline/week') weekReads.push(request.url());
  };
  page.on('request', countHome);
  await nav(page, '目标').click();
  await page.locator('.calendar-day[aria-current="date"]').waitFor();
  assert.deepEqual(weekReads, [], 'opening goals reuses the current week fetched on the record page');
  page.off('request', countHome);
  await nav(page, '记录').click();
  assert.equal(await answer.inputValue(), '来回翻题时保留这段文字');
  await shot(page, 'desktop-answer.png');
  await button(page, '提交回答').focus();
  await page.keyboard.press('Enter');
  await heading(page, order[1].question).waitFor();
  const answers = (await api(context, '/api/assistant/answers', { assistant: true })).answers;
  assert.deepEqual(answers.find(item => item.id === order[0].id).answer, { text: '来回翻题时保留这段文字', option: '乙' });
  await button(page, '稍后再答').click();
  await heading(page, order[2].question).waitFor();
  await button(page, '跳过').click();
  await heading(page, order[3].question).waitFor();
  const pending = await api(context, '/api/questions');
  assert.ok(pending.questions.some(item => item.id === order[1].id));
  assert.ok(!pending.questions.some(item => item.id === order[2].id));

  let pageReads = 0;
  page.on('request', request => {
    if (new URL(request.url()).pathname === '/api/questions' && new URL(request.url()).searchParams.has('before')) pageReads++;
  });
  for (let i = 4; i < order.length - 1; i++) {
    await button(page, '下一题').click();
    await heading(page, order[i].question).waitFor();
  }
  assert.equal(pageReads, 0);
  await button(page, '下一题').click();
  await heading(page, old.question.question).waitFor();
  assert.equal(pageReads, 1);
  assert.deepEqual(await page.locator('.questions .option span').allTextContents(), ['发票', '收据']);
  assert.equal(await answer.getAttribute('rows'), '1');
  await page.getByText('原记录 · 第 3 版', { exact: true }).waitFor();
  assert.match(await page.locator('.question-excerpt').innerText(), /第一条的新版本/);
  await page.locator('.question-context summary').click();
  await page.locator('.question-context img').waitFor();
  await answer.fill('只填文字也可以提交');
  await button(page, '提交回答').click();
  await heading(page, order[19].question).waitFor();

  const wk = await api(context, '/api/target-timeline/week');
  const otherDay = wk.weekStart === wk.today ? wk.weekEnd : wk.weekStart;
  const goals = [
    ['整月项目', 'month', wk.today.slice(0, 7)], ['整周项目', 'week', isoWeek(wk.weekStart)],
    ['日历会议', 'minute', otherDay + 'T09:35'],
    ['每日项目', 'day', otherDay], ['晚间目标', 'hour', otherDay + 'T18'], ['早间目标', 'hour', otherDay + 'T08'],
  ];
  for (const [content, precision, value] of goals) {
    let { document } = await api(context, '/api/ingest', { method: 'POST', data: { content } });
    if (precision === 'week') {
      for (const text of ['整周项目第二版', content]) {
        ({ document } = await api(context, `/api/documents/${document.id}/versions`, {
          method: 'POST', data: { baseVersionId: document.versionId, content: text },
        }));
      }
    }
    await api(context, `/api/documents/${document.id}/target-time`, { method: 'PUT', assistant: true, data: {
      versionId: document.versionId, targetTime: { precision, value },
    } });
  }
  await openAllMemories(page);
  await page.locator('.memory-list .entry').first().waitFor();
  await button(page, '下一页').click();
  await page.getByText('第 2 页', { exact: true }).waitFor();
  await button(page, '上一页').click();
  await page.getByText('第 1 页', { exact: true }).waitFor();

  const reads = [];
  const countWeeks = request => {
    const url = new URL(request.url());
    if (url.pathname === '/api/target-timeline/week') reads.push(url.searchParams.get('date'));
  };
  page.on('request', countWeeks);
  await nav(page, '目标').click();
  const prefetched = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname === '/api/target-timeline/week' && url.searchParams.has('date') && response.ok();
  });
  await button(page, '刷新内容与检查更新').click();
  await prefetched;
  await page.getByRole('button', { name: `${otherDay}，有目标`, exact: true }).click();
  assert.equal(await page.locator('.agenda-date').first().getAttribute('id'), `agenda-${wk.today}`);
  const day = page.locator(`#agenda-${otherDay}`);
  assert.equal(await day.evaluate(node => document.activeElement === node), true);
  assert.deepEqual(await day.locator('..').locator('article pre').allTextContents(), ['每日项目', '早间目标', '日历会议', '晚间目标']);
  assert.equal(await day.locator('..').locator('article', { hasText: '日历会议' }).locator('.hour').textContent(), '09:35');
  assert.equal(await page.locator('.agenda-group').getByText('整周项目', { exact: true }).count(), 1);
  assert.equal(await page.locator('.agenda-group').getByText('整月项目', { exact: true }).count(), 1);
  assert.match(await page.locator('.calendar-day[aria-current="date"]').getAttribute('aria-label'), new RegExp(wk.today));
  const weekGoal = page.locator('.goal-entry', { hasText: '整周项目' });
  await weekGoal.getByRole('button', { name: '复制', exact: true }).click();
  await page.getByText('已复制文字', { exact: true }).waitFor();
  await weekGoal.getByRole('button', { name: '置顶这条记忆' }).click();
  await weekGoal.getByRole('button', { name: '取消置顶这条记忆' }).waitFor();
  await weekGoal.getByRole('button', { name: '历史版本' }).click();
  await page.getByRole('dialog').getByText('整周项目第二版', { exact: true }).waitFor();
  await page.keyboard.press('Escape');
  await page.setViewportSize({ width: 393, height: 852 });
  await page.evaluate(() => scrollTo(0, 0));
  await shot(page, 'mobile-goals.png');
  await button(page, '下一周').click();
  const dates = page.getByRole('navigation', { name: '本周日期' });
  await dates.getByRole('button', { name: new RegExp(wk.weekStart) }).waitFor({ state: 'detached' });
  const nextWeek = await dates.getByRole('button').first().getAttribute('aria-label');
  assert.deepEqual(reads, [null, nextWeek.split('，')[0]]);
  await nav(page, '助理').click();
  await page.goBack();
  assert.equal(await dates.getByRole('button').first().getAttribute('aria-label'), nextWeek);
  await button(page, '上一周').click();
  await page.locator('.calendar-day[aria-current="date"]').waitFor();
  await button(page, '上一周').click();
  await page.locator('.calendar-day[aria-current="date"]').waitFor({ state: 'detached' });
  await button(page, '回到今天').click();
  await page.locator('.calendar-day[aria-current="date"]').waitFor();
  await page.waitForFunction(today => document.activeElement.id === `agenda-${today}`, wk.today);
  assert.equal(reads.length, 3, 'refresh reads current and next, and first visit to the previous week reads once');
  await button(page, '上一周').click();
  await dates.getByRole('button', { name: new RegExp(reads[2]) }).waitFor();
  await button(page, '下一周').click();
  await page.locator('.calendar-day[aria-current="date"]').waitFor();
  await button(page, '下一周').click();
  await dates.getByRole('button', { name: new RegExp(nextWeek) }).waitFor();
  assert.equal(reads.length, 3, 'returning to cached weeks, including empty weeks, does not read again');
  await button(page, '回到今天').click();
  await postponeGoals(page, context, reads[1]);
  assert.equal(reads.length, 3, 'postponement updates both cached weeks without reloading either');
  await weekGoal.getByRole('button', { name: '编辑', exact: true }).click();
  await page.getByRole('textbox', { name: '记忆文字' }).fill('目标页修改的版本');
  await button(page, '保存修改').click();
  await weekGoal.waitFor({ state: 'detached' });
  assert.equal(reads.length, 3, 'document actions update the goal cache locally');
  page.off('request', countWeeks);
  const stale = page.locator('.goal-entry', { hasText: '早间目标' });
  const path = `/api/documents/${await stale.getAttribute('data-entry-id')}/target-time`;
  await button(stale, '延期').click();
  const { versionId } = await api(context, path);
  const targetTime = { precision: 'hour', value: otherDay + 'T11' };
  await api(context, path, { method: 'PUT', data: { versionId, targetTime } });
  await button(page.getByRole('dialog', { name: '目标延期' }), '确认延期').click();
  await page.locator('.toast-error', { hasText: '目标已在别处更改' }).waitFor();
  await stale.getByText('11:00', { exact: true }).waitFor();
  assert.deepEqual((await api(context, path)).targetTime, targetTime);
  await clickMemory(page, '目标页修改的版本');
  assert.equal(await entry(page, '目标页修改的版本').getByRole('button', { name: '取消置顶这条记忆' }).count(), 1);
}

async function workerReady(page) {
  await page.waitForFunction(() => Boolean(navigator.serviceWorker.controller));
}

async function offline(page, context) {
  await nav(page, '记录').click();
  await workerReady(page);
  await context.setOffline(true);
  await page.goto(BASE + '/?app=offline-smoke');
  await heading(page, '记录此刻').waitFor();
  await editor(page).fill('离线也能记录');
  await page.waitForFunction(async () => {
    const keys = await caches.keys();
    const entries = await Promise.all(keys.map(async key => (await caches.open(key)).keys()));
    return entries.flat().every(item => !new URL(item.url).pathname.startsWith('/api/'));
  });
  await context.setOffline(false);
}

async function upgrade(browser) {
  shellMode('legacy');
  const { page, context, errors } = await prepare(browser, { width: 393, height: 852 });
  await page.goto(BASE);
  await workerReady(page);
  await page.locator('#latest-history').waitFor();
  const text = '旧版更新后恢复草稿';
  // Isolate the second chunk until the legacy page has persisted its first chunk.
  const bytes = Buffer.alloc(1300 * 1024, 4);
  let chunks = 0;
  await page.route('**/api/uploads/*', route =>
    route.request().method() === 'PATCH' && ++chunks > 1 ? route.abort('internetdisconnected') : route.continue());
  await page.locator('#content').fill(text);
  await page.locator('#file-input').setInputFiles(file('legacy-draft.bin', 'application/octet-stream', bytes));
  await page.locator('#save-button').click();
  await page.locator('.toast.error.show').waitFor({ timeout: 45000 });
  await page.unroute('**/api/uploads/*');
  await page.evaluate(() => { window.legacyController = navigator.serviceWorker.controller; });
  shellMode('current');
  await page.evaluate(async () => { await (await navigator.serviceWorker.getRegistration()).update(); });
  await page.waitForFunction(() => navigator.serviceWorker.controller !== window.legacyController);
  assert.equal(await editor(page).inputValue(), text);
  assert.equal(await page.locator('#latest-history').count(), 1, 'legacy app defers reload with a draft');
  let resumed = 0;
  page.on('request', request => { if (request.method() === 'PATCH' && request.url().includes('/api/uploads/')) resumed++; });
  await page.reload();
  await heading(page, '记录此刻').waitFor();
  await waitDraft(page, text);
  await page.locator('.draft-file').getByText('legacy-draft.bin', { exact: true }).waitFor();
  await button(page, '记录').click();
  await page.locator('.draft-file').waitFor({ state: 'hidden' });
  assert.equal(resumed, 1);
  await clickMemory(page, 'legacy-draft.bin');

  await nav(page, '记录').click();
  const answer = page.getByRole('textbox', { name: /补充文字/ });
  await answer.fill('页面更新前已输入的回答');
  shellMode('next');
  await page.evaluate(async () => { await (await navigator.serviceWorker.getRegistration()).update(); });
  await page.getByText('应用已更新，提交或清空当前输入后将自动刷新', { exact: true }).waitFor();
  assert.equal(await answer.inputValue(), '页面更新前已输入的回答');
  await button(page, '提交回答').click();
  await page.waitForFunction(() => document.querySelector('meta[name="memory-version"]')?.content?.endsWith('-smoke'));
  assert.deepEqual(errors, []);
  await context.close();
}

async function ossUpload(browser) {
  const { page, context, errors } = await prepare(browser);
  const bytes = Buffer.from('模拟 OSS 附件');
  const name = 'object.txt';
  let puts = 0;
  await context.route('https://memory-oss.invalid/**', async route => {
    const request = route.request();
    const key = path.basename(new URL(request.url()).pathname);
    assert.match(key, /^file_[a-z0-9]+$/i);
    const target = path.join(FIXTURE, 'mock-objects', key);
    if (request.method() === 'PUT') {
      assert.deepEqual(request.postDataBuffer(), bytes);
      assert.equal(request.headers()['x-oss-forbid-overwrite'], 'true');
      fs.writeFileSync(target, bytes, { flag: 'wx' });
      puts++;
      await route.fulfill({ status: 200, headers: { 'Access-Control-Allow-Origin': BASE } });
    } else if (request.method() === 'GET') {
      await route.fulfill({ status: 200, body: fs.readFileSync(target), headers: {
        'Content-Type': 'text/plain', 'Content-Disposition': `attachment; filename="${name}"`,
      } });
    } else {
      assert.equal(request.method(), 'OPTIONS');
      await route.fulfill({ status: 204, headers: {
        'Access-Control-Allow-Origin': BASE, 'Access-Control-Allow-Methods': 'PUT',
        'Access-Control-Allow-Headers': 'content-type,x-oss-forbid-overwrite',
      } });
    }
  });
  await page.goto(BASE);
  await workerReady(page);
  const cutCompletion = route => route.request().method() === 'POST'
    ? route.abort('internetdisconnected') : route.continue();
  await page.route('**/api/uploads/*/complete', cutCompletion);
  await page.locator('#file-input').setInputFiles(file(name, 'text/plain', bytes));
  await button(page, '记录').click();
  await page.getByText(/网络不稳定，上传已暂停/).waitFor();
  assert.equal(puts, 1);
  await page.unroute('**/api/uploads/*/complete', cutCompletion);
  await page.reload();
  await page.locator('.draft-file').getByText(name, { exact: true }).waitFor();
  await button(page, '记录').click();
  await page.locator('.draft-file').waitFor({ state: 'hidden' });
  await clickMemory(page, name);
  assert.equal(puts, 1, 'confirm an existing OSS object without uploading it again');
  const href = await entry(page, name).getByRole('link', { name: '下载' }).getAttribute('href');
  const redirect = await context.request.get(BASE + href, { maxRedirects: 0 });
  assert.equal(redirect.status(), 302);
  assert.equal(redirect.headers()['cache-control'], 'private, no-store');
  const signedUrl = new URL(redirect.headers().location);
  assert.equal(signedUrl.origin, 'https://memory-oss.invalid');
  assert.equal(signedUrl.searchParams.get('fixture'), 'download');
  // Chromium interception applies to the first navigation URL. Open the signed hop directly here.
  const download = page.waitForEvent('download');
  await page.evaluate(url => {
    const link = document.createElement('a');
    link.href = url;
    document.body.append(link);
    link.click();
    link.remove();
  }, signedUrl.href);
  assert.equal((await download).suggestedFilename(), name);
  assert.deepEqual(errors, []);
  await context.close();
}

async function retryAndParallelUploads(browser) {
  shellMode('current');
  const { context, page, errors } = await prepare(browser, { width: 393, height: 852 });
  await page.goto(BASE);
  await editor(page).fill('小图回执重试');
  await page.locator('#file-input').setInputFiles(file('single.png', 'image/png', PNG));
  const writes = [];
  const sessions = [];
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname === '/api/uploads') sessions.push(request.postDataJSON().filename);
    if (url.pathname === '/api/ingest') writes.push(request);
  });
  // Drop the first response after the server has committed, then reload from IndexedDB.
  let receipt;
  await page.route('**/api/ingest?*', async route => {
    const response = await route.fetch();
    assert.equal(response.status(), 201);
    receipt = (await response.json()).document;
    await route.abort('internetdisconnected');
  }, { times: 1 });
  await button(page, '记录').click();
  await page.getByText(/网络不稳定，上传已暂停/).waitFor();
  assert.deepEqual(Object.keys(receipt).sort(), ['id', 'versionId']);
  await page.reload();
  await waitDraft(page, '小图回执重试');
  const replay = page.waitForResponse(r => new URL(r.url()).pathname === '/api/ingest');
  await button(page, '记录').click();
  assert.equal((await replay).status(), 200);
  await waitDraft(page, '');
  assert.equal(writes.length, 2);
  assert.equal(writes[0].headers()['idempotency-key'], writes[1].headers()['idempotency-key']);
  assert.deepEqual(sessions, [], 'a small image should not create a chunked session');
  const single = (await api(context, '/api/documents/' + receipt.id)).document;
  assert.equal(single.files[0].name, 'single.png');
  assert.equal(single.source.channel, 'web');

  // Hold one chunk until the other transfer fails. No new work should start
  // until retry, and the already committed file must keep its position.
  const names = ['first.txt', 'second.txt', 'third.txt'];
  const text = '第一行\n第二行';
  await editor(page).fill(text);
  await page.locator('#file-input').setInputFiles(names.map(name => file(name, 'text/plain', Buffer.from(name))));
  let release;
  const blocked = new Promise(resolve => { release = resolve; });
  let chunks = 0;
  const failOne = async route => {
    if (route.request().method() !== 'PATCH') return route.continue();
    if (++chunks === 1) {
      await blocked;
      return route.continue();
    }
    await route.fulfill({ status: 409, json: { error: '模拟分片失败' } });
  };
  await page.route('**/api/uploads/*', failOne);
  const conflict = page.waitForResponse(r => r.request().method() === 'PATCH' && r.status() === 409);
  await button(page, '记录').click();
  await conflict;
  assert.equal(sessions.length, 2);
  assert.equal(await editor(page).getAttribute('readonly'), '');
  release();
  await page.getByText('模拟分片失败').waitFor();
  await page.unroute('**/api/uploads/*', failOne);
  assert.equal(writes.length, 2, 'incomplete attachments must not create a record');
  assert.equal(sessions.length, 2);
  const saved = page.waitForResponse(r => new URL(r.url()).pathname === '/api/ingest');
  await button(page, '记录').click();
  const id = (await (await saved).json()).document.id;
  await waitDraft(page, '');
  const multi = (await api(context, '/api/documents/' + id)).document;
  assert.equal(multi.content, text);
  assert.deepEqual(multi.files.map(item => item.name), names);
  assert.deepEqual(sessions.sort(), names);
  assert.deepEqual(errors, []);
  await context.close();
}

async function tasksAndCalendar(browser) {
  const { page, context, errors } = await prepare(browser, { width: 320, height: 720 });
  const raw = '会议\n开始：2026-12-07T09:00:00+08:00\n结束：2026-12-07T10:10:00+08:00';
  await page.route('**/api/documents?*', route => {
    if (new URL(route.request().url()).searchParams.get('section') === 'pinned') {
      return route.fulfill({ json: { documents: [], nextCursor: null } });
    }
    const doc = { content: raw, files: [], version: 1, capturedAt: new Date().toISOString() };
    return route.fulfill({ json: { documents: [
      { ...doc, id: 'calendar', source: { kind: 'google_calendar' } },
      { ...doc, id: 'ordinary' },
    ], nextCursor: null } });
  });
  await page.goto(BASE);
  await openAllMemories(page);
  const entries = page.locator('.memory-list article');
  assert.equal(await entries.first().locator('pre').textContent(), '会议\n开始：2026-12-07 09:00:00\n结束：2026-12-07 10:10:00');
  assert.equal(await entries.last().locator('pre').textContent(), raw);
  await entries.first().getByRole('button', { name: '编辑', exact: true }).click();
  assert.equal(await page.getByRole('textbox', { name: '记忆文字' }).inputValue(), raw);
  await page.keyboard.press('Escape');
  await page.locator('.status-button').click();
  const health = page.locator('.task-health');
  await health.locator('summary').waitFor();
  assert.equal(await health.getAttribute('open'), null);
  await health.locator('summary').click();
  for (const label of ['备份', '异地备份', '备份完整性检查', 'AI 助理', '日历同步']) {
    await health.locator('strong,dt').filter({ hasText: label }).first().waitFor();
  }
  await shot(page, 'task-health.png');
  await page.keyboard.press('Escape');
  await nav(page, '设置').click();
  await page.locator('.task-list').getByText('AI 助理', { exact: true }).waitFor();
  await shot(page, 'settings.png');
  const usageShot = name => SHOTS && page.locator('.model-usage').screenshot({
    path: path.join(SHOTS, 'usage-' + name + '.png'),
    style: '.site-header, .toast { visibility: hidden; }',
  });
  let missingBill = false;
  let poeFailed = false;
  await page.route('**/api/copilot/usage*', async route => {
    const points = (length, unit) => Array.from({ length }, (_, i) => {
      const date = new Date(Date.UTC(2027, 0, 1, 20) - (length - i - 1) * unit * 3600000).toISOString();
      return { label: unit === 1 ? date.slice(5, 16).replace('T', ' ') : date.slice(0, 10),
        calls: 0, tokens: 0, ...(unit === 1 ? {} : { costUsd: 0 }) };
    });
    const json = { configured: true, scope: '指定项目', total: {}, otherCostUsd: 0, fetchedAt: '2027-01-01T20:00:00Z',
      days: points(30, 24), hours: points(24, 1) };
    const spikes = [[3, 120000, 0.24], [5, 250000, 0.025], [13, 100000, 1], [14, 50000, 0.125],
      [22, 200000, 0.4], [29, 20000, 0.2]];
    for (const [i, tokens, costUsd] of spikes) Object.assign(json.days[i], { calls: 1, tokens, costUsd });
    Object.assign(json.hours.at(-1), { calls: 1, tokens: 20000 });
    Object.assign(json.total, { calls: 6, tokens: 740000, costUsd: 1.99 });
    json.categories = { input: { tokens: 320000, costUsd: 0.64 }, output: { tokens: 120000, costUsd: 1.2 },
      cacheRead: { tokens: 250000, costUsd: 0.025 }, cacheWrite: { tokens: 50000, costUsd: 0.125 } };
    if (missingBill) {
      for (const item of [json.total, ...json.days, ...Object.values(json.categories)]) item.costUsd = null;
    }
    const poe = { ...json, scope: 'Poe 账户的全部 API 调用', points: 1200, missingCost: 0,
      days: points(30, 24), hours: points(24, 1), total: { calls: 4, tokens: 11000, costUsd: 0.0325 },
      categories: Object.fromEntries(['input', 'output', 'cacheRead', 'cacheWrite'].map((key, i) =>
        [key, { tokens: [2000, 1000, 1000, 7000][i], costUsd: null }])) };
    Object.assign(poe.days.at(-1), poe.total);
    Object.assign(poe.hours.at(-1), { calls: 4, tokens: 11000 });
    if (poeFailed) return route.fulfill({ json: { ...json, providers: { openai: json }, errors: { poe: 'Poe 统计授权失败' } } });
    const summary = JSON.parse(JSON.stringify(json));
    summary.providers = { openai: json, poe };
    summary.errors = {};
    json.missingCost = summary.missingCost = missingBill ? 6 : 0;
    Object.assign(summary.total, { calls: 10, tokens: 751000, costUsd: missingBill ? 0.0325 : 2.0225 });
    Object.assign(summary.days.at(-1), { calls: 5, tokens: 31000, costUsd: missingBill ? 0.0325 : 0.2325 });
    Object.assign(summary.hours.at(-1), { calls: 5, tokens: 31000 });
    for (const [key, item] of Object.entries(summary.categories)) item.tokens += poe.categories[key].tokens;
    return route.fulfill({ json: summary });
  });
  for (const [key, label, time] of [['backup', '备份', '04:35'], ['analysis', 'AI 助理', '05:56'], ['calendar', '日历同步', '06:15']]) {
    await page.locator('.task-list').getByText(label, { exact: true }).click();
    await current(page, '设置');
    const toggle = page.getByRole('switch').first();
    assert.equal(await toggle.isDisabled(), key !== 'calendar');
    await page.getByLabel('每日执行时间').fill(time);
    if (key === 'analysis') {
      await page.getByLabel('每周整理日').selectOption('4');
      await page.getByLabel('每周执行时间').fill('05:15');
      assert.equal(await page.getByText(/余额|校准|估算费用/).count(), 0);
      await page.locator('.usage-total').getByText('$2.02').waitFor();
      const sources = page.getByRole('group', { name: '用量来源' });
      assert.equal(await page.locator('.usage-providers li').count(), 2);
      await usageShot('summary-mobile');
      await sources.getByRole('button', { name: 'Poe' }).click();
      await page.locator('.usage-total').getByText('$0.0325').waitFor();
      await page.getByText(/1,200 积分/).waitFor();
      assert.match(await page.locator('.chart-detail').innerText(), /11,000 tokens/);
      await sources.getByRole('button', { name: 'OpenAI' }).click();
      await page.locator('.usage-total').getByText('$1.99').waitFor();
      await page.locator('.usage-counts').getByText('250K tokens').waitFor();
      await usageShot('mobile');
      await button(page, '按小时').click();
      await heading(page, '近 24 小时趋势').waitFor();
      assert.match(await page.locator('.chart-detail').innerText(), /20,000 tokens/);
      assert.doesNotMatch(await page.locator('.chart-detail').innerText(), /\$/);
      await button(page, '按天').click();
      const chart = page.getByRole('slider', { name: '选择时间查看用量' });
      await chart.press('Home');
      assert.equal(await chart.getAttribute('aria-valuenow'), '0');
    }
    if (key === 'backup') await page.getByLabel('完整性检查').selectOption('monthly');
    if (key === 'calendar') {
      await toggle.click();
      await page.getByLabel('排除的日历').fill('^生日$\n假日');
    }
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 320);
    await shot(page, key + '-settings.png');
    const response = page.waitForResponse(r => r.url().endsWith('/api/tasks/' + key) && r.request().method() === 'PATCH');
    await button(page, '保存设置').click();
    assert.equal((await response).status(), 200);
    await page.locator('.task-form button:disabled', { hasText: '保存设置' }).waitFor();
    const saved = (await api(context, '/api/tasks'))[key];
    assert.equal(saved.schedule, time);
    if (key === 'calendar') {
      assert.equal(saved.paused, true);
      assert.deepEqual(saved.excludePatterns, ['^生日$', '假日']);
    }
    if (key === 'analysis') {
      assert.equal(saved.weeklyWeekday, 4);
      assert.equal(saved.weeklySchedule, '05:15');
      const refreshing = page.waitForRequest(request => request.url().endsWith('/api/copilot/usage?refresh=true'));
      await button(page, '刷新用量').click();
      await refreshing;
      await page.locator('.usage-total').getByText('$1.99').waitFor();
      if (SHOTS) {
        await page.setViewportSize({ width: 1120, height: 1000 });
        await usageShot('desktop');
        await page.setViewportSize({ width: 320, height: 720 });
      }
      missingBill = true;
      await button(page, '刷新用量').click();
      await page.getByText(/暂无官方账单/).waitFor();
      assert.equal(await page.locator('.usage-total strong').innerText(), '6 次调用');
      assert.doesNotMatch(await page.locator('.model-usage').innerText(), /\$/);
      await usageShot('no-bill');
      await button(page, '汇总').click();
      await page.getByText(/OpenAI 仍有费用未出账/).waitFor();
      assert.equal(await page.locator('.usage-total strong').innerText(), '$0.0325');
      await usageShot('summary-partial');
      poeFailed = true;
      await button(page, '刷新用量').click();
      await page.getByText(/本次汇总未包含该服务/).waitFor();
      await page.getByRole('group', { name: '用量来源' }).getByRole('button', { name: 'Poe' }).click();
      assert.equal(await page.locator('.usage-total').count(), 0);
      assert.equal(await page.locator('.usage-chart').count(), 0);
      await page.getByRole('group', { name: '用量来源' }).getByRole('button', { name: 'OpenAI' }).click();
      await page.getByText(/暂无官方账单/).waitFor();
    }
    if (key === 'backup') assert.equal(saved.checkFrequency, 'monthly');
    await page.goBack();
  }
  assert.deepEqual(errors, []);
  await context.close();
}

async function providerSettings(browser) {
  const { page, context, errors } = await prepare(browser, { width: 320, height: 780 });
  await page.goto(BASE + '?page=settings-analysis');
  await page.getByText('尚未连接官方统计').waitFor();
  await page.getByText(/OPENAI_ADMIN_KEY 或 Poe 官方接口/).waitFor();
  const multi = page.getByRole('switch', { name: '启用多活' });
  const aux = page.getByLabel('启用 aux');
  const priority = page.getByLabel('aux 优先级');
  assert.equal(await multi.isChecked(), false);
  assert.equal(await aux.isChecked(), false);
  await multi.check();
  await aux.check();
  await priority.fill('10');
  const calls = page.getByLabel('模型调用上限');
  const tokens = page.getByLabel('Token 预算');
  assert.equal(await calls.inputValue(), '5');
  assert.equal(await tokens.inputValue(), '64000');
  await calls.fill('0');
  assert.equal(await calls.evaluate(el => el.validity.valid), false);
  await calls.fill('4');
  await tokens.fill('48000');
  assert.equal(await page.locator('.provider-role').filter({ hasText: '多活' }).count(), 2);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 320);
  await shot(page, 'provider-settings.png');
  const response = page.waitForResponse(r => r.url().endsWith('/api/tasks/analysis') && r.request().method() === 'PATCH');
  await button(page, '保存设置').click();
  const saved = await (await response).json();
  assert.ok(saved.multiActive && saved.providers[1].enabled);
  assert.equal(saved.askMaxCalls, 4);
  assert.equal(saved.askTokenBudget, 48000);
  assert.ok(!/fixture-aux|service.invalid/.test(JSON.stringify(saved)));
  await page.reload();
  await priority.waitFor();
  assert.equal(await priority.inputValue(), '10');
  assert.equal(await calls.inputValue(), '4');
  assert.equal(await tokens.inputValue(), '48000');
  assert.ok(await multi.isChecked() && await aux.isChecked());
  await page.locator('.status-button').click();
  const health = page.locator('.task-health');
  await health.locator('summary').click();
  await health.locator('dt').filter({ hasText: '模型额度' }).getByText('严重').waitFor();
  await health.getByText(/aux 报告额度耗尽/).waitFor();
  await page.keyboard.press('Escape');
  await priority.fill('20');
  await page.locator('.provider-role', { hasText: '备用' }).waitFor();
  await aux.uncheck();
  await page.getByLabel('启用 OpenAI').uncheck();
  assert.ok(await button(page, '保存设置').isDisabled());
  assert.deepEqual(errors, []);
  await context.close();
}

async function privateWorkflows(browser) {
  const { page, context, errors } = await prepare(browser, { width: 320, height: 730 });
  page.setDefaultTimeout(6000);
  const assertFits = async () => assert.ok(await page.evaluate(() => {
    const dialog = document.querySelector('dialog[open]');
    return document.documentElement.scrollWidth <= innerWidth && (!dialog || dialog.scrollWidth <= dialog.clientWidth);
  }), 'the page and the dialog fit horizontally');
  const create = async content => (await api(context, '/api/ingest', { method: 'POST', data: { content } })).document;
  const target = async (doc, value, auto = false) =>
    api(context, '/api/documents/' + doc.id + '/target-time', { method: 'PUT', assistant: true, data: {
      versionId: doc.versionId, targetTime: { value, precision: value.length === 10 ? 'day' : 'hour' }, onlyIfPending: auto,
    } });
  const week = await api(context, '/api/target-timeline/week');
  const day = week.weekStart;
  const next = new Date(Date.parse(day) + 86400000).toISOString().slice(0, 10);
  const ticket = await create(day + ' G1234，10:36 从甲城东出发，11:43 到达乙城南。');
  await target(ticket, day + 'T10');
  const diary = await create('# 日记｜' + day + '\n## 4. 明日计划\n- [ ] 测试次日提醒');
  await target(diary, day);
  const demo = await create('QZM 示例工具联调');
  await page.goto(BASE);
  await nav(page, '设置').click();
  await page.getByText('校正历史时间', { exact: true }).click();
  await page.locator('.candidate', { hasText: '10:36' }).waitFor();
  await assertFits();
  await shot(page, 'history-preview.png');
  await button(page, '全选本页').click();
  await page.getByRole('button', { name: /确认应用/ }).click();
  await page.getByText(/已应用 2 条/).waitFor();
  await nav(page, '目标').click();
  await button(page, '刷新内容与检查更新').click();
  await page.locator('#agenda-' + next).locator('..').locator('.event-hint', { hasText: '测试次日提醒' }).waitFor();
  const card = page.locator('.goal-entry[data-entry-id="' + ticket.id + '"]');
  await card.locator('.hour', { hasText: '10:36' }).waitFor();
  await button(card, '延期').click();
  const dialog = page.getByRole('dialog');
  await assertFits();
  assert.equal(await button(dialog, '分钟').getAttribute('aria-pressed'), 'true');
  const later = new Date(Date.parse(day) + 9 * 86400000).toISOString().slice(0, 10);
  await dialog.locator('input[type=date]').fill(later);
  await dialog.locator('input[type=time]').fill('16:28');
  await button(dialog, '确认延期').click();
  await dialog.waitFor({ state: 'detached' });
  assert.equal((await api(context, '/api/documents/' + ticket.id + '/target-time')).targetTime.value, later + 'T16:28');

  await nav(page, '设置').click();
  await page.getByText('个人画像与偏好', { exact: true }).click();
  await button(page, '新增').click();
  await dialog.getByLabel('类型').selectOption('term');
  assert.equal(await dialog.getByLabel('主题').inputValue(), 'term');
  await dialog.getByLabel('适用范围').fill('隔离测试记录');
  await dialog.getByLabel('理解内容').fill('非公开的学习依据');
  await dialog.getByLabel('短称').fill('QZM');
  await dialog.getByLabel('检索别名').fill('示例检索词');
  page.once('dialog', d => d.dismiss());
  await page.goBack();
  assert.equal(await dialog.getByLabel('短称').inputValue(), 'QZM');
  assert.equal(new URL(page.url()).searchParams.get('page'), 'profile');
  await assertFits();
  await button(dialog, '保存').click();
  const term = page.locator('.learning-item', { hasText: '隔离测试记录' });
  await button(term, '预览旧记录').click();
  await page.locator('.candidate input').check();
  await page.getByRole('button', { name: /确认应用/ }).click();
  await page.getByText(/已关联 1 个版本/).waitFor();
  const search = async q => (await api(context, '/api/documents?q=' + encodeURIComponent(q))).documents;
  assert.equal((await search('示例检索词'))[0].id, demo.id);
  assert.equal((await search('非公开的学习依据')).length, 0);
  await shot(page, 'profile.png');
  page.once('dialog', d => d.accept());
  await button(term, '停用').click();
  await button(term, '恢复使用').waitFor();
  assert.equal((await search('示例检索词')).length, 0);
  await button(term, '恢复使用').click();
  await button(term, '预览旧记录').waitFor();
  assert.equal((await search('示例检索词')).length, 0);
  await button(term, '纠正').click();
  await dialog.getByLabel('理解内容').fill('示例含义已纠正');
  await button(dialog, '保存').click();
  await term.locator(':scope > p', { hasText: '示例含义已纠正' }).waitFor();

  await nav(page, '设置').click();
  await page.getByRole('link', { name: /回顾/ }).click();
  await current(page, '设置');
  await page.getByRole('link', { name: '返回设置' }).waitFor();
  await page.locator('.digest-counts').waitFor();
  await shot(page, 'weekly.png');
  await button(page, '月报').click();
  await page.locator('.digest-counts').waitFor();
  await assertFits();
  await button(page, '前一月').click();
  await button(page, '本月').click();
  await page.locator('.review-line', { hasText: 'QZM' }).waitFor();
  await button(page, '项目').click();
  await button(page, '新建项目').click();
  await dialog.getByLabel('项目名称').fill('示例项目');
  await dialog.getByLabel('关联关键词').fill('QZM，测试次日提醒');
  await button(dialog, '创建项目').click();
  const line = page.locator('.review-line', { hasText: 'QZM' });
  await button(line, '加入项目').click();
  await dialog.getByLabel('记录类型').selectOption('decision');
  await dialog.getByLabel('原因或结果').fill('先验证需求');
  await dialog.getByLabel('下一步').fill('小范围试用');
  await assertFits();
  await button(dialog, '保存标记').click();
  await page.locator('.milestones', { hasText: '先验证需求' }).waitFor();
  await shot(page, 'project.png');
  await api(context, '/api/documents/' + demo.id + '/versions', { method: 'POST',
    data: { content: '已修订的记录', baseVersionId: demo.versionId } });
  await button(page, '刷新内容与检查更新').click();
  await button(page, '查看引用版本').click();
  await dialog.getByText('QZM 示例工具联调').waitFor();
  await page.keyboard.press('Escape');
  await button(page, '周报').click();
  await page.locator('.milestones', { hasText: '小范围试用' }).waitFor();
  for (const width of [320, 393, 432, 651, 760, 830, 1024]) {
    await page.setViewportSize({ width, height: 830 });
    await assertFits();
    const bar = await page.getByRole('navigation', { name: '主导航' }).boundingBox();
    if (width <= 650) assert.equal(bar.y + bar.height, 830);
    else assert.ok(bar.y + bar.height <= 60);
  }
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await shot(page, 'review-desktop.png');
  await clickMemory(page, '已修订的记录');
  const revised = entry(page, '已修订的记录');
  assert.equal(await button(revised, '加入项目').count(), 0);
  await button(revised, '未归类').click();
  await dialog.getByLabel('示例项目').check();
  await button(dialog, '保存').click();
  await dialog.waitFor({ state: 'detached' });
  await button(revised, '示例项目').waitFor();
  assert.deepEqual(errors, []);
  await context.close();
}

async function recommendations(browser) {
  const { page, context, errors } = await prepare(browser, { width: 320, height: 760 });
  await page.goto(BASE);
  const raw = '嗯，周五，周五讨论一下那个搜索改进。';
  await editor(page).fill(raw);
  await button(page, '记录').click();
  await waitDraft(page, '');
  await button(page, '查看 3 份推荐').click();
  const dialog = page.getByRole('dialog', { name: '整理推荐' });
  await dialog.getByText('查看原记录', { exact: false }).click();
  await dialog.getByText(raw, { exact: true }).waitFor();
  await button(dialog, '产品需求').click();
  const draft = dialog.getByRole('textbox', { name: '整理稿正文' });
  assert.equal(await draft.inputValue(), '搜索改进\n周五讨论范围。');
  assert.equal(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth), true);
  await shot(page, 'recommendations-mobile.png');
  await button(dialog, '关闭').click();
  await clickMemory(page, raw);
  const card = entry(page, raw);
  assert.equal(await button(card, '历史版本').count(), 0);
  await button(card, '搜索优化').waitFor();
  assert.equal(await button(card, '加入项目').count(), 0);
  await button(card, '整理推荐').click();
  await button(dialog, '行动清单').click();
  const revised = '周五\n- 讨论搜索改进\n- 核对实际命中率';
  await draft.fill('   ');
  assert.ok(await button(dialog, '确认采用').isDisabled());
  await draft.fill(revised);
  await button(dialog, '产品需求').click();
  assert.equal(await draft.inputValue(), '搜索改进\n周五讨论范围。');
  await draft.fill('另一份草稿，不应保存');
  await button(dialog, '行动清单').click();
  assert.equal(await draft.inputValue(), revised);
  page.once('dialog', prompt => prompt.dismiss());
  await button(dialog, '关闭').click();
  assert.equal(await draft.inputValue(), revised);
  await shot(page, 'edited-recommendation-mobile.png');
  await button(dialog, '确认采用').click();
  await dialog.waitFor({ state: 'detached' });
  const updated = entry(page, '核对实际命中率');
  await button(updated, '搜索优化').waitFor();
  const checkDecided = async row => {
    await row.waitFor();
    for (const label of ['记忆同步', '整理推荐', '加入项目']) assert.equal(await button(row, label).count(), 0);
    assert.equal(await row.locator('.project-badge').count(), 1);
  };
  await checkDecided(updated);
  await shot(page, 'accepted-mobile.png');
  await button(updated, '历史版本').click();
  const history = page.getByRole('dialog', { name: '历史版本' });
  await history.getByText(raw, { exact: true }).waitFor();
  assert.equal(await history.locator('.version').first().locator('pre').textContent(), revised);
  assert.equal(await history.locator('.version').count(), 2);
  await page.keyboard.press('Escape');
  await nav(page, '记录').click();
  await page.locator('.recent-recommendation').waitFor({ state: 'hidden' });
  // Use the real owner routes and background worker. Only the remote model and
  // memory provider are stubbed by --recommendations in the fixture process.
  await nav(page, '助理').click();
  await button(page, '今天先做什么？').click();
  await page.locator('.assistant-turn pre').getByText('周五讨论搜索改进。').waitFor();
  await page.locator('.assistant-turn .retrieval').getByText(/查阅笔记、事项.*模型调用 2 次/).waitFor();
  await page.locator('.assistant-turn summary').click();
  await page.locator('.assistant-turn').getByText('周五 - 讨论搜索改进', { exact: false }).first().waitFor();
  const task = page.getByRole('checkbox', { name: '完成准备搜索改进方案' });
  await task.click();
  await page.locator('.past-tasks > summary').click();
  await page.getByLabel('准备搜索改进方案的状态').selectOption('waiting');
  await task.waitFor();
  await button(page, '项目').click();
  await page.locator('.assistant-overview').getByText('搜索优化', { exact: true }).waitFor();
  await shot(page, 'assistant-live-api.png');
  const project = page.locator('.assistant-project', { has: heading(page, '搜索优化') });
  await project.locator('.citations summary').click();
  await button(project, '查看原文').first().click();
  await page.getByRole('button', { name: /调整项目归属/ }).click();
  const form = page.getByRole('dialog', { name: '调整项目归属' });
  assert.ok(await form.getByLabel('搜索优化').isChecked());
  await form.getByLabel('项目名称').fill('界面迭代');
  await shot(page, 'source-membership.png');
  await button(form, '保存').click();
  await heading(page, '界面迭代').waitFor();
  await project.locator('.citations summary').waitFor();
  const secondary = page.locator('.assistant-project', { hasText: '界面迭代' });
  await secondary.locator('.citations summary').click();
  await button(secondary, '查看原文').first().click();
  await page.getByRole('button', { name: /搜索优化、界面迭代/ }).click();
  await form.getByLabel('搜索优化').uncheck();
  await button(form, '保存').click();
  await form.waitFor({ state: 'detached' });
  await project.locator('.citations').waitFor({ state: 'detached' });
  await heading(page, '界面迭代').waitFor();
  assert.equal(await project.locator('.citations').count(), 0);
  await openAllMemories(page);
  await button(updated, '界面迭代').waitFor();
  await nav(page, '记录').click();
  const original = '保留这段原始笔记，周五再检查搜索效果。';
  await editor(page).fill(original);
  await button(page, '记录').click();
  await button(page, '查看 3 份推荐').click();
  await draft.fill('拒绝后不应写入');
  await button(dialog, '保留原文').click();
  await dialog.waitFor({ state: 'detached' });
  await page.locator('.recent-recommendation').waitFor({ state: 'hidden' });
  await clickMemory(page, original);
  const kept = entry(page, original);
  await checkDecided(kept);
  await page.reload();
  await current(page, '回忆');
  assert.equal(await memoryView(page, '全部').getAttribute('aria-pressed'), 'true');
  await checkDecided(kept);
  await checkDecided(updated);
  assert.equal(await button(kept, '历史版本').count(), 0);
  await shot(page, 'kept-mobile.png');
  await nav(page, '记录').click();
  await heading(page, '需要整理搜索场景吗？').waitFor();
  await page.getByRole('radio', { name: '需要', exact: true }).check();
  assert.equal(await page.locator('#answer-text').inputValue(), '');
  const tops = await page.locator('.question-actions button').evaluateAll(buttons => buttons.map(b => b.offsetTop));
  assert.equal(new Set(tops).size, 1);
  await page.locator('.questions').evaluate(el => el.scrollIntoView({ block: 'center' }));
  if (SHOTS) await page.locator('.questions').screenshot({ path: path.join(SHOTS, 'choice-mobile.png') });
  const answered = page.waitForResponse(r => r.url().endsWith('/response') && r.request().method() === 'POST');
  await button(page, '提交回答').click();
  const saved = await answered;
  assert.ok(saved.ok());
  assert.deepEqual(saved.request().postDataJSON(), { action: 'answer', option: '需要', text: '' });
  assert.deepEqual(errors, []);
  await context.close();
}

async function projectProfile(page, profile, edits) {
  const open = button(page, '查看客户迁移的档案');
  const view = page.getByRole('dialog', { name: '项目档案 · 客户迁移' });
  const form = page.getByRole('dialog', { name: '修改档案 · 客户迁移' });
  const save = button(form, '保存档案');
  await open.click();
  await view.getByText('仅含数据迁移，不含硬件采购').waitFor();
  await view.getByText('迁移计划', { exact: true }).waitFor();
  await view.locator('.citations summary').click();
  assert.equal(await view.locator('.citation').count(), 2);
  assert.ok(await view.evaluate(el => el.scrollWidth <= el.clientWidth));
  await shot(page, 'project-profile-mobile.png');
  await button(view, '修改档案').click();
  assert.ok(await save.isDisabled());
  assert.ok(await form.evaluate(el => el.scrollWidth <= el.clientWidth));
  const description = form.getByLabel('一句话简介', { exact: true });
  await description.fill('   ');
  await form.getByText('请填写一句话简介').waitFor();
  assert.ok(await save.isDisabled());
  await description.fill('迁移客户资料');
  await button(form, '一句话简介交还 AI').click();
  assert.ok(await description.isDisabled());
  await button(form, '一句话简介撤销交还').click();
  assert.ok(await save.isDisabled());
  await button(form, '一句话简介交还 AI').click();
  const aliases = form.getByLabel('别名');
  await aliases.fill(Array.from({ length: 13 }, (_, i) => '别名' + i).join('\n'));
  assert.ok(await save.isDisabled());
  await aliases.fill('迁移计划\n 试迁移 ');
  await form.getByLabel('项目状态').selectOption('paused');
  await form.getByLabel('详情与边界').fill('包含数据核验\n不含硬件采购');
  await save.click();
  await form.waitFor({ state: 'hidden' });
  assert.deepEqual(edits[0], { revision: 2, aliases: ['迁移计划', '试迁移'], status: 'paused',
    details: '包含数据核验\n不含硬件采购', unlock: ['description'] });
  await page.locator('.assistant-project').getByText('已暂停 · 迁移客户资料').waitFor();
  await open.click();
  await view.getByText('迁移计划、试迁移').waitFor();
  await button(view, '修改档案').click();
  await form.getByLabel('近期进展').fill('刚确认新日期');
  profile.revision += 1;
  profile.summary = '正在等待确认';
  await save.click();
  await form.getByText('档案已更新，请重新加载').waitFor();
  assert.equal(await form.getByLabel('近期进展').inputValue(), '刚确认新日期');
  await button(form, '重新加载档案').click();
  await form.locator('.profile-previous summary').click();
  await form.getByText('刚确认新日期').waitFor();
  assert.equal(await form.getByLabel('近期进展').inputValue(), '正在等待确认');
  await form.getByLabel('近期进展').fill('确认下周二迁移');
  await save.click();
  await form.waitFor({ state: 'hidden' });
  assert.deepEqual(edits[2], { revision: 4, summary: '确认下周二迁移' });
  await page.locator('.assistant-project').getByText('确认下周二迁移').waitFor();
}

async function personalProfile(page, sources, messages) {
  const statement = '更正一下，以后先给结论，也不要每周提醒我了。';
  const updatedAt = sources[0].capturedAt;
  const chat = { id: 'style', context: '回答顺序', value: '先给结论', kind: 'preference', topic: 'preference',
    status: 'confirmed', origin: 'chat', protected: true, statement, updatedAt, revision: 2,
    history: [{ context: '报告格式', value: '先讲背景', origin: 'week', updatedAt }] };
  const stopped = { id: 'reminder', context: '例会提醒', value: '每周提醒一次', kind: 'preference',
    topic: 'work', status: 'disabled', origin: 'chat', statement, revision: 1 };
  const items = [chat, stopped,
    { id: 'answer', context: '预约', value: '周末不约会', kind: 'observation', origin: 'answer', topic: 'life',
      status: 'confirmed', question: '周末安排会议吗？', sourceAnswer: '尽量不要', sources: [], revision: 1 },
    { id: 'summary', context: '本月计划', value: '推进迁移', kind: 'preference', origin: 'day', topic: 'focus',
      status: 'pending', sources, revision: 3 },
    { id: 'old', context: '旧记录', value: '曾经的计划', kind: 'observation', status: 'confirmed', revision: 0 }];
  const edits = [];
  await page.route('**/api/profile', route => route.fulfill({ json: { items, nextCursor: null } }));
  await page.route('**/api/profile/*', route => {
    assert.equal(route.request().method(), 'PATCH');
    const item = items.find(i => route.request().url().endsWith('/' + i.id));
    const patch = route.request().postDataJSON();
    edits.push(patch);
    Object.assign(item, patch, { revision: item.revision + 1, protected: true });
    return route.fulfill({ json: { item } });
  });
  await page.route('**/api/copilot/ask', route => {
    const { question, threadId } = route.request().postDataJSON();
    assert.equal(question, statement);
    const message = { id: 'correction', question, threadId, createdAt: updatedAt, answer: '好的，我会照做。',
      profileChanges: [chat, stopped].map(({ id, context, value, status }) =>
        ({ id, context, value, action: status === 'disabled' ? 'disable' : 'set' })) };
    messages.push(message);
    return route.fulfill({ json: { message } });
  });
  const prompt = page.getByRole('textbox', { name: '问助理' });
  const changes = page.locator('.profile-changes');
  assert.equal(await changes.count(), 0);
  await prompt.fill(statement);
  await button(page, '发送').click();
  await changes.getByText('已更新 · 回答顺序').waitFor();
  await changes.getByText('已停用 · 例会提醒').waitFor();
  await prompt.fill('准备继续追问');
  await changes.getByRole('link', { name: '查看个人画像' }).click();
  await heading(page, '个人画像与偏好').waitFor();
  const card = context => page.locator('.learning-item', { has: heading(page, context) });
  const corrected = card(chat.context);
  await corrected.getByText('已固定').waitFor();
  assert.equal(await button(page, '确认').count(), 0);
  await corrected.locator('.learning-evidence > summary').click();
  await corrected.getByText(statement).waitFor();
  await corrected.getByText('先讲背景').waitFor();
  await corrected.getByText('报告格式').waitFor();
  await shot(page, 'profile-changes-mobile.png');
  const answer = card('预约');
  await answer.locator('.learning-evidence > summary').click();
  await answer.getByText('周末安排会议吗？').waitFor();
  await answer.getByText('尽量不要').waitFor();
  await card('旧记录').locator('.learning-evidence > summary').click();
  await card('旧记录').getByText('这条记录没有保留原始依据。').waitFor();
  const summary = card('本月计划');
  await summary.getByText('生效中').waitFor();
  await summary.locator('.learning-evidence > summary').click();
  await summary.locator('.citations summary').click();
  assert.equal(await summary.locator('.citation').count(), 2);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 320);
  await button(summary, '纠正').click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('类型').selectOption('observation');
  await dialog.getByLabel('主题').selectOption('goal');
  await dialog.getByLabel('理解内容').fill('交付迁移报告');
  await button(dialog, '保存').click();
  await summary.getByText('交付迁移报告').waitFor();
  assert.equal(edits[0].topic, 'goal');
  assert.equal(edits[0].kind, 'observation');
  assert.ok(!('status' in edits[0]));
  await button(card('例会提醒'), '恢复使用').click();
  await button(card('例会提醒'), '停用').waitFor();
  assert.deepEqual(edits[1], { revision: 1, status: 'confirmed' });
  await page.getByRole('link', { name: '直接告诉助理' }).click();
  await changes.waitFor();
  assert.equal(await changes.count(), 1);
  assert.equal(await prompt.inputValue(), '准备继续追问');
  await prompt.fill('');
}

// Keep agent requests offline. Source and history reads go through the real, isolated API.
async function assistant(browser) {
  const { page, context, errors } = await prepare(browser, { width: 320, height: 760 }, 'block');
  const { document: note } = await api(context, '/api/ingest', { method: 'POST', data: { content: '测试甲 明天讨论迁移' } });
  const { document: other } = await api(context, '/api/ingest', { method: 'POST', data: { content: '测试乙 周五交付 ' + Date.now() } });
  const sources = [note, other].map(doc => ({ documentId: doc.id, versionId: doc.versionId,
    excerpt: doc.content, capturedAt: doc.capturedAt }));
  await api(context, '/api/documents/' + note.id + '/versions', { method: 'POST',
    data: { content: '测试甲 已改期', baseVersionId: note.versionId } });
  const questions = [
    { id: 'first', question: '你最常用哪个名称？', context: '用于识别项目简称', options: ['候选甲', '候选乙'] },
    { id: 'next', question: '两条记录属于同一项目吗？', options: [], sources },
  ];
  const submitted = [], asks = [], messages = [];
  const task = { id: 'plan', title: '确认会议日期', project: '客户迁移', status: 'open', reason: '会议时间有变化', sources };
  let project = '待确认项目';
  const projectRow = { id: 'migration', name: '客户迁移', summary: '等待客户确认', sources,
    description: '迁移客户资料', status: 'active', aliases: ['迁移计划'] };
  const profile = { ...projectRow, details: '仅含数据迁移，不含硬件采购', revision: 2, lockedFields: ['description'] };
  const edits = [];
  const overview = { enabled: true, message: '', messages, tasks: [task],
    projects: [projectRow],
    reviews: [
      { kind: 'day', date: '2027-01-03', summary: '会议改期', suggestions: ['核对日程'], sources },
      { kind: 'week', date: '2026-12-28', summary: '本周已交付测试报告', suggestions: [], sources,
        profileChanges: [{ id: 'pilot', context: '项目交付', value: '倾向先做小规模试验', sources: [sources[1]] }] },
    ] };
  await page.route('**/api/questions', route => route.fulfill({ json: { questions, nextCursor: null } }));
  await page.route('**/api/questions/*/response', route => {
    submitted.push(route.request().postDataJSON());
    return route.fulfill({ json: { question: questions.shift() } });
  });
  await page.route('**/api/documents?*', async route => {
    const response = await route.fetch();
    const json = await response.json();
    for (const doc of json.documents) {
      if (doc.id === other.id) Object.assign(doc, { project, projects: [project] });
    }
    await route.fulfill({ response, json });
  });
  await page.route('**/api/copilot', route => route.fulfill({ json: overview }));
  await page.route('**/api/copilot/projects/migration', route => {
    const req = route.request();
    if (req.method() === 'PATCH') {
      edits.push(req.postDataJSON());
      const { revision, unlock = [], ...changes } = req.postDataJSON();
      if (revision !== profile.revision) return route.fulfill({ status: 409, json: { error: '档案已更新，请重新加载' } });
      Object.assign(profile, changes, { revision: revision + 1 });
      profile.lockedFields = [...new Set([...profile.lockedFields, ...Object.keys(changes)])].filter(k => !unlock.includes(k));
    } else assert.equal(req.method(), 'GET');
    return route.fulfill({ json: { project: profile } });
  });
  await page.route('**/api/copilot/projects', route => {
    const body = route.request().postDataJSON();
    assert.equal(body.versionId, other.versionId);
    assert.deepEqual(body.projects, ['客户迁移']);
    project = body.projects[0];
    return route.fulfill({ json: { project, projects: [project] } });
  });
  await page.route('**/api/copilot/tasks/plan', route => {
    task.status = route.request().postDataJSON().status;
    return route.fulfill({ json: { task } });
  });
  await page.route('**/api/copilot/ask', route => {
    const req = route.request();
    const json = req.postDataJSON();
    asks.push({ ...json, key: req.headers()['idempotency-key'] });
    if (asks.length === 1) return route.fulfill({ status: 503, json: { error: '暂时无法问答' } });
    const message = { id: String(asks.length), threadId: json.threadId || 'thread-' + asks.length, question: json.question,
      answer: '第' + messages.length + '轮，先确认会议日期。', createdAt: note.capturedAt, sources };
    messages.push(message);
    return route.fulfill({ json: { message } });
  });
  await page.goto(BASE);
  await page.getByRole('radio', { name: '候选甲' }).check();
  await button(page, '提交回答').click();
  await heading(page, '两条记录属于同一项目吗？').waitFor();
  await page.locator('.questions .citations summary').click();
  assert.equal(await page.locator('.questions .citation').count(), 2);
  await page.locator('#answer-text').fill('是的');
  await button(page, '提交回答').click();
  await button(page, '看看有没有新问题').waitFor();
  assert.equal(submitted[0].option, '候选甲');
  assert.equal(submitted[1].text, '是的');
  questions.push({ id: 'extra', question: '还有其他别名吗？', options: [] });
  await button(page, '看看有没有新问题').click();
  await heading(page, '还有其他别名吗？').waitFor();
  await editor(page).fill('保留记录草稿');
  await nav(page, '助理').click();
  await page.getByText('核对日程').waitFor();
  await shot(page, 'assistant-mobile.png');
  const prompt = page.getByRole('textbox', { name: '问助理' });
  await button(page, '今天先做什么？').click();
  await page.getByText('暂时无法问答').waitFor();
  assert.equal(await prompt.inputValue(), '今天先做什么？');
  await button(page, '发送').click();
  await page.getByText('第0轮，先确认会议日期。').waitFor();
  assert.ok(asks[0].key);
  assert.deepEqual(asks[0], asks[1]);
  await page.locator('.assistant-turn .citations summary').click();
  await button(page.locator('.assistant-turn'), '查看原文').first().click();
  const old = page.getByRole('dialog', { name: '引用的历史版本' });
  await old.getByText('测试甲 明天讨论迁移').waitFor();
  await page.keyboard.press('Escape');
  await prompt.fill('什么时间？');
  await nav(page, '记录').click();
  assert.equal(await editor(page).inputValue(), '保留记录草稿');
  await page.goBack();
  await prompt.focus();
  assert.equal(await prompt.inputValue(), '什么时间？');
  await prompt.press('Control+Enter');
  await page.getByText('第1轮，先确认会议日期。').waitFor();
  assert.equal(asks[2].threadId, 'thread-2');
  await button(page, '新对话').click();
  await button(page, '最近对话').click();
  await page.getByRole('dialog').getByText('什么时间？').click();
  await page.getByText('第0轮，先确认会议日期。').waitFor();
  await personalProfile(page, sources, messages);
  await page.getByRole('checkbox', { name: '完成确认会议日期' }).click();
  await page.locator('.past-tasks > summary').click();
  assert.equal(task.status, 'done');
  await page.getByLabel('确认会议日期的状态').selectOption('waiting');
  await page.getByRole('checkbox', { name: '完成确认会议日期' }).waitFor();
  assert.equal(task.status, 'waiting');
  await button(page, '项目').click();
  await page.getByText('等待客户确认').waitFor();
  await projectProfile(page, profile, edits);
  await button(page, '每天').click();
  await page.getByText('会议改期').waitFor();
  await button(page, '每周').click();
  await page.getByText('本周已交付测试报告').waitFor();
  const learned = page.getByRole('region', { name: '本周画像变化' });
  await learned.getByText('倾向先做小规模试验').waitFor();
  await learned.getByRole('link', { name: '查看或纠正画像' }).waitFor();
  for (const width of [320, 393, 432, 651, 760, 830, 1024]) {
    await page.setViewportSize({ width, height: 830 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
  }
  await shot(page, 'assistant-desktop.png');
  await clickMemory(page, other.content);
  await button(entry(page, other.content), project).click();
  await page.getByRole('checkbox', { name: '待确认项目' }).uncheck();
  await page.getByRole('dialog').getByLabel('项目名称').fill('客户迁移');
  await button(page.getByRole('dialog'), '保存').click();
  await button(entry(page, other.content), '客户迁移').waitFor();
  assert.equal(project, '客户迁移');
  messages.splice(0, messages.length, { id: 'last', threadId: 'expires', question: '这条对话即将到期',
    answer: '临时答复', sources: [], createdAt: new Date(Date.now() - 86400000 + 2500).toISOString(),
    expiresAt: new Date(Date.now() + 2500).toISOString() });
  await nav(page, '助理').click();
  await button(page, '最近对话').click();
  await page.getByRole('dialog').getByText('这条对话即将到期').waitFor();
  await page.getByRole('dialog').waitFor({ state: 'hidden', timeout: 6000 });
  assert.equal(await button(page, '最近对话').count(), 0);
  assert.deepEqual(errors, []);
  await context.close();
}

async function run() {
  if (SHOTS) fs.mkdirSync(SHOTS, { recursive: true });
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'chrome',
    args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    if (process.env.MEMORY_SMOKE_ASSISTANT_ONLY === '1') {
      await assistant(browser);
      process.stdout.write('助理问答、来源核对、项目和事项纠正、连续答题通过\n');
      return;
    }
    if (process.env.MEMORY_SMOKE_RECOMMENDATIONS_ONLY === '1') {
      await recommendations(browser);
      await providerSettings(browser);
      process.stdout.write('整理稿编辑与切换、保留原文、确认采用、项目归属及版本历史通过\n');
      return;
    }
    if (OSS_ONLY) {
      await ossUpload(browser);
      process.stdout.write('模拟 OSS 直传、断点确认和签名下载通过\n');
      return;
    }
    if (process.env.MEMORY_SMOKE_REVIEW_ONLY === '1') {
      await privateWorkflows(browser);
      process.stdout.write('个人画像、历史整理、分钟延期、回顾和项目追踪通过\n');
      return;
    }
    await tasksAndCalendar(browser);
    process.stdout.write('后台任务状态、设置和日历时间展示通过\n');
    const { page, context, errors } = await prepare(browser);
    const id = await attachmentsAndMemory(page, context);
    process.stdout.write('页面导航、记忆和附件通过\n');
    await questionsAndGoals(page, context, id);
    process.stdout.write('答题、分页和目标周历通过\n');
    await offline(page, context);
    assert.deepEqual(errors, []);
    await context.close();
    await upgrade(browser);
    process.stdout.write('PWA 离线启动、旧版草稿续传与延后刷新通过\n');
    await retryAndParallelUploads(browser);
    process.stdout.write('单图回执重放、并行上传中断与重试通过\n');
    await privateWorkflows(browser);
    process.stdout.write('个人画像、历史整理、分钟延期、回顾和项目追踪通过\n');
    await assistant(browser);
    process.stdout.write('助理问答、来源核对、项目和事项纠正、连续答题通过\n');
  } finally {
    await browser.close();
    shellMode('current');
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
