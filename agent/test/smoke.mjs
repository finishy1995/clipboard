// Exercise the actual SDK runner and the audited local tool wrapper. No credentials,
// provider, cloud orchestration or database, only two loopback sockets.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { once } from 'node:events';
import { createServer } from 'node:http';
import { setTimeout as sleep } from 'node:timers/promises';

const host = '127.0.0.1';
const now = '2027-01-01T08:00:00+08:00';
const message = { kind: 'ask', now, question: '上次做到哪儿了？',
  profileItems: [{ id: 'pref-1', key: 'notes', topic: 'preference', context: '笔记',
    value: '优先看进展', protected: true, disabled: false, revision: 2 }],
  notes: [{ id: 'v1', text: '整理完成，等确认。', capturedAt: now }] };
const answer = { answer: '已整理，正在等待确认。', sourceIds: ['v1'], searches: [], profileChanges: [] };
const calls = [];
let registration;
const receiver = createServer(async (req, res) => {
  let raw = '';
  for await (const part of req) raw += part;
  if (req.url === '/agent/capabilities') registration = JSON.parse(raw);
  if (req.url === '/tool/execute') {
    const call = JSON.parse(raw);
    calls.push(call);
    const projectSelection = JSON.stringify(call.arguments.tools ?? []).includes('read_project_details');
    const tool = projectSelection
      ? { id: 'select1', name: 'read_project_details', args: { projectIds: ['p1'] } }
      : { id: 'read1', name: 'read_notes', args: { numbers: [1] } };
    const result = call.arguments.tools?.length
      ? { content: '', tool_calls: [tool] } : { content: JSON.stringify(answer) };
    const body = call.tool_name !== 'invoke_llm'
      ? { proceed: true, route_to: 'callback' }
      : { proceed: true, status: 'success', result };
    return res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify(body));
  }
  if (/workflow|attempt/i.test(req.url)) return res.writeHead(404).end();
  res.writeHead(200, { 'content-type': 'application/json' }).end('{}');
});

const reserve = createServer().listen(0, host);
await once(reserve, 'listening');
receiver.listen(0, host);
await once(receiver, 'listening');
const port = reserve.address().port;
const token = randomUUID();
const oe = 'http://' + host + ':' + receiver.address().port;
const url = 'http://' + host + ':' + port;
await new Promise(resolve => reserve.close(resolve));

const child = spawn(process.execPath, ['dist/memory_assistant/main.js'], {
  stdio: ['ignore', 'pipe', 'pipe'],
  env: {
    APP_HOST: host, APP_PORT: String(port), APP_ID: 'memory-assistant', OE_URL: oe,
    RUNNER_MODE: 'aer', ORG_ID: 'test', PROJECT_ID: 'test', LLM_API_KEY: randomUUID(),
    RUNNER_AUTH_TOKEN: token, RUNNER_AUTH_REQUIRED: 'true', AGENTIC_WORKLOAD_ALLOW_PLAINTEXT_SERVING: '1',
  },
});
const exit = once(child, 'exit');
let log = '';
for (const stream of [child.stdout, child.stderr]) stream.on('data', bytes => log += bytes);
try {
  let health;
  for (let i = 0; i < 150 && child.exitCode === null; i++) {
    const response = await fetch(url + '/health', { signal: AbortSignal.timeout(1000) }).catch(() => null);
    if (response?.ok) { health = await response.json(); break; }
    await sleep(100);
  }
  assert.equal(health?.component, 'memory-assistant');
  assert.equal(registration.framework, 'langgraph');
  assert.equal(registration.features.memory, false);
  async function execute(packet) {
    const response = await fetch(url + '/execute', {
      method: 'POST', signal: AbortSignal.timeout(15000),
      headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        execution_id: randomUUID(), session_id: randomUUID(), workspace_id: 'memory-assistant', user_id: 'test',
        platform_api_url: oe, message: JSON.stringify(packet),
      }),
    });
    const body = await response.json();
    assert.equal(body.status, 'completed');
    return JSON.parse(body.result);
  }
  const project = { id: 'p1', name: '手记', description: '家庭笔记', aliases: [], status: 'active' };
  const selection = await execute({ ...message, selectProjects: true, projectLimit: 1, projects: [project] });
  assert.deepEqual(selection, { projectIds: ['p1'] });
  assert.deepEqual(calls.map(call => call.tool_name), ['invoke_llm']);
  assert.equal(calls[0].arguments.tool_choice, 'required');
  calls.length = 0;
  const details = { ...project, details: '仅限家庭记录', summary: '测试中', notes: [], lockedFields: [] };
  assert.deepEqual(await execute({ ...message, projectDetails: [details] }), answer);
  assert.deepEqual(calls.map(call => call.tool_name), ['invoke_llm', 'read_notes', 'invoke_llm']);
  assert.equal(calls[0].arguments.tool_choice, 'required');
  assert.equal(calls[1].tool_call_id, 'read1');
  assert.equal(calls[2].arguments.options.response_format.json_schema.name, 'memory_ask');
  assert.ok(calls[2].arguments.options.response_format.json_schema.schema.required.includes('profileChanges'));
  assert.equal(calls[2].arguments.options.reasoning.effort, 'low');
  assert.deepEqual(JSON.parse(calls[2].arguments.messages.at(-1).content).notes, message.notes);
  assert.deepEqual(JSON.parse(calls[2].arguments.messages.at(-1).content).profileItems, message.profileItems);
  assert.deepEqual(JSON.parse(calls[2].arguments.messages.at(-1).content).projectDetails, [details]);
  console.log('SDK 已启动，读工具、模型选择和答复格式检查通过。');
} catch (error) {
  console.error(log.replaceAll(token, '[hidden]'));
  throw error;
} finally {
  if (child.exitCode === null) child.kill('SIGTERM');
  await exit;
  receiver.close();
}
