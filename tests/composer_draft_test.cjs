const assert = require('node:assert/strict');
const { test } = require('node:test');

global.window = { addEventListener() {} };
global.localStorage = { getItem() { return null; } };
const { draftStore } = require('../frontend/src/draft.js');
const { createComposerDraft } = require('../frontend/src/composer-draft.js');

function fixture(t) {
  const rows = new Map();
  const calls = [];
  const saved = [];
  const create = () => createComposerDraft(() => {}, () => saved.push(true));
  t.mock.method(draftStore, 'get', async key => rows.get(key));
  t.mock.method(draftStore, 'put', async (key, value) => {
    calls.push(key);
    rows.set(key, value);
  });
  t.mock.method(draftStore, 'delete', async key => rows.delete(key));
  t.mock.method(draftStore, 'clear', async () => rows.clear());
  return { rows, calls, saved, create };
}

test('typing coalesces queued metadata and persists the retry key before sending', async t => {
  const { rows, calls, saved, create } = fixture(t);
  const draft = create();
  await draft.restore();
  let key;
  t.mock.method(global, 'fetch', async (url, options) => {
    assert.equal(url, '/api/ingest?receipt=true');
    const meta = rows.get('meta');
    assert.equal(meta.text, '一条记录');
    assert.equal(meta.pendingSave.key, options.headers['Idempotency-Key']);
    assert.deepEqual(JSON.parse(options.body), { content: meta.text, fileIds: [] });
    if (!key) {
      key = meta.pendingSave.key;
      return Response.json({});
    }
    assert.equal(meta.pendingSave.key, key);
    return Response.json({ document: { id: 'doc_a', versionId: 'doc_a' } });
  });
  for (const text of ['一', '一条', '一条记', '一条记录']) draft.setText(text);
  assert.equal(await draft.save(), false);
  assert.deepEqual(calls, ['meta']);
  assert.equal(draft.getSnapshot().text, '一条记录');
  assert.equal(saved.length, 0);
  const restored = create();
  await restored.restore();
  assert.equal(await restored.save(), true);
  assert.equal(saved.length, 1);
  assert.equal(rows.size, 0);
});

test('multiline text keeps its line endings and a small photo still has a resumable session', async t => {
  const { rows, calls, create } = fixture(t);
  const draft = create();
  await draft.restore();
  const text = '第一行\n\n第二行';
  draft.addFiles([new File(['photo'], 'phone.jpg', { type: 'image/jpeg' })], true);
  draft.setText(text);
  t.mock.method(global, 'fetch', async (path, request) => {
    if (path === '/api/uploads') return Response.json({ uploadId: 'up_1', chunkSize: 1024, received: 0 });
    if (path === '/api/uploads/up_1') {
      assert.equal(rows.get('meta').files[0].uploadId, 'up_1');
      assert.match(calls[0], /^file:/);
      return Response.json({ received: 5 });
    }
    if (path === '/api/uploads/up_1/complete') return Response.json({ file: { id: 'file_1' } });
    assert.equal(path, '/api/ingest?receipt=true');
    assert.deepEqual(JSON.parse(request.body), { content: text, fileIds: ['file_1'] });
    assert.equal(rows.get('meta').files[0].fileId, 'file_1');
    return Response.json({ document: { id: 'doc_b', versionId: 'doc_b' } });
  });
  assert.equal(await draft.save(), true);
  assert.equal(rows.size, 0);
});
