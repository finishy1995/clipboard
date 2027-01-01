import { randomUUID } from 'node:crypto';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { HumanMessage } from '@langchain/core/messages';
import { tool } from '@langchain/core/tools';
import { ChatOpenAI } from '@langchain/openai';
import { buildGraph } from '../dist/memory_assistant/graph.js';
import { decode, checkedReply } from '../dist/memory_assistant/protocol.js';
import { registerTools } from '../dist/memory_assistant/tools.js';

const now = '2027-01-01T09:00:00+08:00';
const ask = { kind: 'ask', now, question: '第一件事做什么？' };
const note = { id: 'v1', text: '周五准备材料。', capturedAt: now };
const project = { id: 'p1', name: '演练', description: '准备会议材料', aliases: ['预演'], status: 'active' };
const details = { ...project, summary: '等待材料', details: '周五前收齐', lockedFields: ['name', 'description'],
  notes: [{ ...note, id: 'v3', text: '上次会议缺手册。', project: '演练', description: '缺手册' }] };
const catalog = { projects: [project, { ...project, id: 'p2', name: '归档', status: 'archived' }],
  selectProjects: true, projectLimit: 1 };
const update = { name: project.name, description: project.description, aliases: project.aliases,
  status: project.status, details: details.details, summary: '准备材料', sourceIds: ['v1'] };
const review = { summary: '计划准备材料', sourceIds: ['v1'], suggestions: [],
  projects: [], tasks: [], observations: [], questions: [], resolved: [] };
const weekTools = { read_records: [], search_records: [], read_projects: [], read_tasks: [],
  read_profile: [], read_reviews: [] };
const preference = { id: 'pref-1', key: 'meeting-prep', topic: 'preference', context: '会议',
  value: '提前一天准备材料', protected: true, disabled: false, revision: 3 };
const change = { id: preference.id, key: preference.key, topic: preference.topic, context: preference.context,
  value: '提前两天准备材料', action: 'set', quote: '我以后开会都提前两天准备材料' };
const respond = (answer, sourceIds = []) => ({ answer, sourceIds, searches: [], profileChanges: [] });
const read = (name, args = {}) => ({
  type: 'function_call', id: randomUUID(), call_id: randomUUID(), name,
  arguments: JSON.stringify(args), status: 'completed',
});
const reply = data => [{
  type: 'message', role: 'assistant', status: 'completed', id: randomUUID(),
  content: [{ type: 'output_text', text: JSON.stringify(data), annotations: [] }],
}];

function simulated(output, usage) {
  const tools = [];
  registerTools({ tool: spec => fn => tools.push(tool(fn, spec)) });
  const model = new ChatOpenAI({
    apiKey: randomUUID(), model: 'gpt-6.2-sol', maxRetries: 0, useResponsesApi: true,
    modelKwargs: { store: false },
    configuration: {
      baseURL: 'http://127.0.0.1:1/v1',
      fetch: async (_, init) => {
        const request = JSON.parse(init.body);
        assert.equal(request.store, false);
        const selected = JSON.parse(request.input.at(-1).content);
        return Response.json({
          id: randomUUID(), object: 'response', status: 'completed', model: request.model,
          output: output(request, selected), usage,
        });
      },
    },
  });
  const graph = buildGraph(model, tools);
  return async packet => {
    const result = await graph.invoke({ messages: [new HumanMessage(JSON.stringify(packet))] });
    return JSON.parse(result.messages.at(-1).text);
  };
}

test('六种任务先调用一次项目工具，仅返回目录中去重后的 ID，允许没有相关项目', async () => {
  const prompt = readFileSync(new URL('../prompts/select_projects.txt', import.meta.url), 'utf8').trim();
  const packets = [
    { ...ask, history: [{ question: '哪场会？', answer: '上周的会议。' }] },
    { kind: 'note', now, notes: [note] },
    { kind: 'day', now, period: '2027-01-01', notes: [note] },
    { kind: 'week', now, period: '2026-12-28', notes: [note] },
    { kind: 'answer', now, feedback: { question: '哪场会？', answer: '上周。' } },
    { kind: 'project', now, context: ['初始化演练项目'] },
  ];
  let rounds = 0;
  const run = simulated((request, selected) => {
    const input = packets[rounds++];
    assert.equal(request.input[0].content, prompt);
    assert.equal(request.tool_choice, 'required');
    assert.equal(request.parallel_tool_calls, false);
    assert.deepEqual(request.tools.map(t => t.name), ['read_project_details']);
    assert.deepEqual(request.tools[0].parameters.required, ['projectIds']);
    assert.equal(request.tools[0].parameters.additionalProperties, false);
    assert.equal(request.tools[0].parameters.properties.projectIds.items.type, 'string');
    assert.equal(request.tools[0].parameters.properties.projectIds.maxItems, 1);
    for (const [key, value] of Object.entries(input)) assert.deepEqual(selected[key], value);
    assert.deepEqual(selected.projects, catalog.projects);
    assert.equal(selected.projectLimit, 1);
    assert.ok(!('projectDetails' in selected));
    assert.ok(!('profileItems' in selected));
    return [read('read_project_details', { projectIds: input.kind === 'week' ? [] : ['p1', 'p1'] })];
  });
  for (const input of packets) {
    const result = await run({ ...input, ...catalog, projectDetails: [details], profileItems: [preference] });
    assert.deepEqual(result, { projectIds: input.kind === 'week' ? [] : ['p1'] });
  }
  assert.equal(rounds, packets.length);
});

test('项目读取拒绝未知 ID、超出限额、非法参数以及未按约定调用工具', async () => {
  const packet = { ...ask, ...catalog };
  const select = projectIds => read('read_project_details', { projectIds });
  for (const calls of [
    [], [read('read_notes')], [select(['p1']), select(['p2'])], [select(['not-in-catalog'])],
    [select(['p1', 'p2'])], [select([12])], [select('p1')], [read('read_project_details', { projectIds: [], sql: '' })],
  ]) {
    await assert.rejects(simulated(() => calls)(packet), /选择项目|项目参数无效|超出本次目录/);
  }
  for (const projectLimit of [undefined, -1, 1.5]) {
    assert.throws(() => decode(JSON.stringify({ ...packet, projectLimit })), /输入缺少必要字段/);
  }
});

test('模型实际选择作用域内的三个只读工具，结构化回答只能引用所选笔记和日程', async () => {
  const packet = {
    ...ask, notes: [note, { ...note, id: 'v2', text: '无关的另一条资料' }],
    projects: [project],
    schedule: [{ id: 'cal', text: '会议', target: '2027-01-01T14:00' }],
    tasks: [{ id: 'task', title: '带好资料', project: '演练', reason: '下午有会议', status: 'open' }],
    pending: [{ id: 'q1', question: '尚未确认的问题' }],
  };
  let rounds = 0;
  const expected = respond('先准备下午的会议材料。', ['v1', 'cal']);
  const run = simulated((request, selected) => {
    rounds++;
    if (request.tools) {
      assert.equal(request.tool_choice, 'required');
      assert.deepEqual(request.tools.map(t => t.name), ['read_notes', 'read_projects', 'read_schedule']);
      assert.equal(selected.notes[0].number, 1);
      assert.ok(!('id' in selected.notes[0]));
      return [read('read_notes', { numbers: [1, 1, 800] }), read('read_schedule'), read('read_projects')];
    }
    assert.equal(request.text.format.name, 'memory_ask');
    assert.equal(request.text.format.strict, true);
    assert.equal(request.reasoning.effort, 'low');
    assert.deepEqual(selected.notes, [note]);
    assert.deepEqual(selected.projects, packet.projects);
    assert.deepEqual(selected.tasks, packet.tasks);
    assert.deepEqual(selected.schedule, packet.schedule);
    assert.deepEqual(selected.pending, []);
    return reply(expected);
  });
  assert.deepEqual(await run(packet), expected);
  assert.equal(rounds, 2);
});

test('问答保留已读取的项目详情，允许引用详情笔记，禁止引用项目 ID', async () => {
  const packet = { ...ask, notes: [note], projects: [project], projectDetails: [details] };
  const expected = respond('上次会议缺手册。', ['v3']);
  const run = simulated((request, selected) => {
    if (request.tools) return [read('read_notes', { numbers: [1] })];
    assert.deepEqual(selected.projects, [project]);
    assert.deepEqual(selected.projectDetails, [details]);
    return reply(expected);
  });
  assert.deepEqual(await run(packet), expected);
  assert.deepEqual(await run({ ...packet, extended: true }), expected);
  assert.throws(() => checkedReply(decode(JSON.stringify(packet)), JSON.stringify(respond('错误', ['p1']))),
    /未读取的来源/);
});

test('复用工作流并发问答时读取上下文相互独立', async () => {
  const run = simulated((request, data) => request.tools
    ? [read('read_notes', { numbers: [1] })] : reply(respond(data.notes[0].text, [data.notes[0].id])));
  const examples = Array.from({ length: 6 }, (_, index) => ({ ...note, text: '测试' + index, id: 'v' + index }));
  const actual = await Promise.all(examples.map(row => run({ ...ask, notes: [row] })));
  assert.deepEqual(actual, examples.map(row => respond(row.text, [row.id])));
});

test('模型不能选未知工具或把未读取笔记作为证据', async () => {
  const packet = { ...ask, notes: [note, { ...note, id: 'v2' }] };
  await assert.rejects(simulated(() => [read('unknown')])(packet), /未提供的工具/);
  const hidden = simulated(request => request.tools
    ? [read('read_notes', { numbers: [1] })] : reply(respond('虚构', ['v2'])));
  await assert.rejects(hidden(packet), /未读取的来源/);
});

test('仅可发起一次补充搜索，空资料也应诚实给出最终回答', async () => {
  const partial = { ...respond('不确定'), searches: ['酒店', ' ', 'x'.repeat(40)] };
  const run = simulated(() => reply(partial));
  assert.deepEqual(await run(ask), { ...respond(''), searches: ['酒店'] });
  assert.deepEqual(await run({ ...ask, extended: true }), respond('不确定'));
  const extended = simulated((request, data) => {
    assert.equal(request.tools, undefined);
    assert.deepEqual(data.notes, [note]);
    return reply(respond('已找到。', ['v1']));
  });
  assert.deepEqual(await extended({ ...ask, extended: true, notes: [note] }), respond('已找到。', ['v1']));
  assert.throws(() => checkedReply({ ...decode(JSON.stringify(ask)), extended: true },
    JSON.stringify({ ...partial, answer: '' })), /结果格式无效/);
});

test('问答保留有效画像和用户校正，同一轮可新增、纠正、停用或明确恢复', async () => {
  const disable = { ...change, id: 'pref-2', key: 'meeting-day', action: 'disable',
    value: '', quote: '请停用周五开会的偏好' };
  const restore = { ...change, id: 'pref-3', key: 'meeting-hour',
    value: '优先排上午', quote: '恢复上午优先的会议安排' };
  const create = { ...change, id: '', key: 'writing', context: '周报',
    value: '写中文', quote: '以后周报请写中文' };
  const profileChanges = [change, disable, restore, create];
  const packet = { ...ask, question: profileChanges.map(c => c.quote).join('。'), notes: [note],
    profile: ['会议：提前一天准备材料', '会议：周五优先'],
    profileItems: [preference,
      { ...preference, id: disable.id, key: disable.key, value: '周五优先' },
      { ...preference, id: restore.id, key: restore.key, disabled: true, value: '' }] };
  const expected = { ...respond('按这次说明，会议材料提前两天准备。'), profileChanges };
  const run = simulated((request, data) => {
    if (request.tools) {
      assert.ok(!('profileItems' in data));
      return [read('read_notes', { numbers: [1] })];
    }
    assert.deepEqual(data.profile, packet.profile);
    assert.deepEqual(data.profileItems, packet.profileItems);
    const { schema } = request.text.format;
    assert.ok(schema.required.includes('profileChanges'));
    assert.equal(schema.properties.profileChanges.maxItems, 4);
    assert.deepEqual(schema.properties.profileChanges.items.required.toSorted(), Object.keys(change).toSorted());
    return reply(expected);
  });
  assert.deepEqual(await run(packet), expected);
});

test('画像变更必须来自本轮原话，拒绝未知或错配 ID 和无效值，保留正常回答', () => {
  const packet = decode(JSON.stringify({ ...ask, question: change.quote, profileItems: [preference],
    history: [{ question: '请提前一周', answer: '一周' }], notes: [note] }));
  const result = profileChanges => JSON.parse(checkedReply(packet, JSON.stringify({
    ...respond('会前准备材料。', ['v1']), profileChanges,
  })));
  for (const invalid of [
    { id: 'unknown' }, { id: '' }, { key: 'other' }, { quote: '' }, { quote: '我' }, { quote: '请提前一周' },
    { quote: note.text }, { quote: '以后都提前两天准备材料' }, { action: 'disable' }, { value: ' ' },
    { context: '' }, { id: '', key: 'Bad-key' }, { id: '', key: 'x'.repeat(81) }, { topic: 'wrong' },
    { value: '字'.repeat(401) }, { context: '字'.repeat(401) }, { action: 'delete' },
    { id: '', key: 'new', action: 'disable', value: '' },
  ]) {
    assert.deepEqual(result([{ ...change, ...invalid }]), respond('会前准备材料。', ['v1']));
  }
  assert.deepEqual(result([change, { ...change, value: '不同值' }]).profileChanges, []);
  assert.deepEqual(result(change).profileChanges, []);
  assert.deepEqual(result([change, { key: 'bad' }]).profileChanges, [change]);
  assert.deepEqual(result(Array.from({ length: 5 }, (_, i) => ({
    ...change, id: '', key: 'pref-' + i,
  }))).profileChanges, []);
});

test('请求补查不携带画像变更，最终答复才可提出本轮纠正', async () => {
  const packet = { ...ask, question: '请记住，' + change.quote + '。上次会上缺什么？', profileItems: [preference] };
  const final = { ...respond('缺手册。', ['v1']), profileChanges: [change] };
  const run = simulated((request, input) => reply(input.extended
    ? final : { ...respond(''), searches: ['手册'], profileChanges: [change] }));
  assert.deepEqual(await run(packet), { ...respond(''), searches: ['手册'] });
  assert.deepEqual(await run({ ...packet, notes: [note], extended: true }), final);
});

test('自动学习需本轮证据，不能覆盖受保护或停用项，项目初始化不学习', () => {
  const profileItems = [preference, { ...preference, id: 'p2', key: 'old', disabled: true, value: '' },
    { ...preference, id: 'p3', key: 'work-hours', protected: false }];
  const input = { kind: 'week', now, period: '2027-01-01', notes: [note], projectDetails: [details], profileItems };
  const entry = { id: 'p3', basis: 'explicit', quotes: ['上午开会'], key: 'work-hours', topic: 'work', context: '工作安排', value: '上午开会', sourceIds: ['v1'] };
  const observe = (packet, observations) => JSON.parse(checkedReply(decode(JSON.stringify(packet)),
    JSON.stringify({ ...review, ...(packet.kind === 'week' ? { tools: weekTools } : {}), observations }))).observations;
  assert.deepEqual(observe(input, [entry]), [entry]);
  for (const invalid of [
    { id: 'missing' }, { id: 'pref-1', key: preference.key }, { id: 'p2', key: 'old' },
    { id: '', key: 'old' }, { id: '', key: preference.key }, { id: '', key: 'work-hours' },
    { sourceIds: [] }, { sourceIds: ['v3'] }, { sourceIds: ['v1', 'unknown'] },
  ]) {
    assert.deepEqual(observe(input, [{ ...entry, ...invalid }]), []);
  }
  assert.deepEqual(observe({ ...input, kind: 'project', context: ['补充档案'] }, [entry]), []);
  assert.throws(() => decode(JSON.stringify({ ...input, profileItems: [{ ...preference, disabled: true }] })),
    /输入缺少必要字段/);
});

test('五种整理任务复用完整 JSON 契约，无需等用户批准，历史档案不能变成本轮新证据', async () => {
  const kinds = {
    note: {
      ...review, analysis: { title: '材料', tags: ['材料'], aliases: [], description: '周五准备材料' },
      recommendations: [], profileClues: [], targetTime: { precision: 'day', value: '2027-01-01' },
    },
    day: { summary: '计划准备材料', sourceIds: ['v1'], observations: [], suggestions: [], resolved: [],
      tools: { read_records: [], search_records: [], read_tasks: [], read_profile: [], read_projects: [],
        request_reanalysis: [], ask_user: [
      { question: '准备哪一份？', options: [], context: '', sourceIds: ['v1'] },
      { question: '还有其他计划吗？', options: [], context: '', sourceIds: [] },
    ] } },
    week: { ...review, tools: weekTools, projects: [update] },
    project: { ...review, projects: [update] },
    answer: { ...review, analysis: null, observations: [
      { id: '', key: 'meeting', topic: 'work', context: '会议', value: '会前一天准备材料', sourceIds: [] },
    ] },
  };
  const run = simulated((request, data) => {
    const { format } = request.text;
    assert.equal(format.name, 'memory_' + data.kind);
    assert.deepEqual(format.schema.required.toSorted(), Object.keys(kinds[data.kind]).toSorted());
    assert.equal(format.schema.additionalProperties, false);
    if (data.kind === 'day') {
      assert.equal(format.schema.properties.projects, undefined);
      assert.deepEqual(format.schema.properties.tools.required.toSorted(), Object.keys(kinds.day.tools).toSorted());
    } else {
      assert.deepEqual(format.schema.properties.projects.items.required.toSorted(), Object.keys(update).toSorted());
    }
    assert.deepEqual(data.projectDetails, [details]);
    assert.equal(format.strict, true);
    assert.equal(request.reasoning.effort, 'medium');
    assert.equal(request.tools, undefined);
    return reply(kinds[data.kind]);
  });
  for (const kind of Object.keys(kinds)) {
    const packet = { kind, now, period: '2027-01-01', notes: [note],
      projects: [project], projectDetails: [details], context: ['演练项目'],
      feedback: { question: '何时准备？', answer: '一般提前一天' } };
    assert.deepEqual(await run(packet), kinds[kind]);
    const invalid = kind === 'day'
      ? { ...kinds.day, tools: { ...kinds.day.tools, ask_user: [{ ...kinds.day.tools.ask_user[0], sourceIds: ['v3'] }] } }
      : { ...kinds[kind], projects: [{ ...update, sourceIds: ['v3'] }] };
    assert.throws(() => checkedReply(decode(JSON.stringify(packet)), JSON.stringify(invalid)), /未读取的来源/);
  }
  const packet = decode(JSON.stringify({ kind: 'note', now, notes: [note] }));
  const proposed = { ...kinds.note, recommendations: [{ template: 'note', content: '候选' }] };
  assert.deepEqual(JSON.parse(checkedReply(packet, JSON.stringify(proposed))), kinds.note);
  assert.throws(() => checkedReply(packet, JSON.stringify({ ...review })), /结果格式无效/);
});

test('长文本可读，畸形请求和错误输出不回显原始材料', () => {
  const content = 'z'.repeat(200 * 1024);
  const packet = decode(JSON.stringify({ kind: 'note', now, notes: [{ ...note, text: content }] }));
  assert.equal(packet.notes[0].text, content);
  for (const value of ['格式错误', JSON.stringify({ kind: '非法操作', now }), JSON.stringify({ kind: 'note', now }),
    JSON.stringify({ kind: 'project', now, context: [' '] })]) {
    assert.throws(() => decode(value), { message: '助理输入缺少必要字段、格式无效或过长' });
  }
  assert.throws(() => checkedReply(packet, '不可解析'), { message: '助理结果格式无效或引用了未读取的来源' });
});

test('工作区按调用回传用量，多项目记录保留全部项目，不将用量拼入模型证据', async () => {
  const usage = { input_tokens: 120, output_tokens: 12, total_tokens: 132,
    input_tokens_details: { cached_tokens: 15, cache_write_tokens: 7 } };
  const run = simulated((request, selected) => {
    if (request.tools?.length) return [read('read_notes', { numbers: [1] })];
    assert.deepEqual(selected.notes[0].projects, ['项目一', '项目二']);
    assert.equal(selected._usage, undefined);
    return reply(respond('检查完成', [note.id]));
  }, usage);
  const result = await run({ ...ask, includeUsage: true, notes: [{ ...note, projects: ['项目一', '项目二'] }] });
  assert.equal(result._usage.length, 2);
  assert.equal(result._usage[0].usage.input_tokens, 120);
  assert.equal(result._usage[1].usage.input_tokens_details.cache_write_tokens, 7);
  assert.equal(result._usage[1].usage.input_tokens_details.cached_tokens, 15);
  assert.equal(result._usage[1].model, 'gpt-6.2-sol');
});

test('每日回顾保留两天的目录、健康汇总和受限的文字工具结果，支持申请单条复核', async () => {
  const row = { ...note, title: '准备材料', analyzed: true, source: 'manual', edited: true, revisedAt: now };
  const schedule = [{ id: 'cal', kind: 'calendar', source: 'google_calendar', title: '组会',
    target: '2027-01-02T10:00', text: '组会' }];
  const packet = { kind: 'day', now, period: '2027-01-01', tomorrow: '2027-01-02',
    notes: [row], schedule, projects: [{ ...project, summary: '进展' }], health: { steps: 3080, sleepMinutes: 410 } };
  const tools = { read_records: [], search_records: [], read_projects: [], read_tasks: [],
    read_profile: [], ask_user: [], request_reanalysis: [] };
  const repair = { versionId: note.id, sourceIds: [note.id], field: 'targetTime', quote: '周五', reason: '漏了时间' };
  const report = { summary: '明天有组会', sourceIds: ['cal'], suggestions: [], observations: [], resolved: [], tools };
  const run = simulated((request, data) => {
    assert.equal(request.text.format.name, 'memory_day');
    assert.equal(data.tomorrow, packet.tomorrow);
    assert.deepEqual(data.health, packet.health);
    assert.deepEqual(data.schedule, schedule);
    assert.deepEqual(data.notes, [row]);
    assert.deepEqual(data.projects, packet.projects);
    if (!data.toolResults) {
      return reply({ ...report, summary: '', sourceIds: [], tools: {
        ...tools, read_records: [{ id: note.id, offset: 0 }] } });
    }
    assert.equal(data.toolResults[0].records[0].text, note.text);
    return reply({ ...report, tools: { ...tools, request_reanalysis: [repair] } });
  });
  const first = await run(packet);
  assert.deepEqual(first.tools.read_records, [{ id: note.id, offset: 0 }]);
  const second = await run({ ...packet, toolResults: [{ records: [
    { id: note.id, text: note.text, offset: 0, more: false },
  ] }] });
  assert.deepEqual(second.tools.request_reanalysis, [repair]);
  const check = { kind: 'note', now, notes: [row], recommend: false,
    repair: { ...repair, previous: { title: '待办' }, evidence: [] } };
  assert.deepEqual(decode(JSON.stringify(check)).repair, check.repair);
});

test('日周各步骤的结构只开放当步工具，交接只带精简结论和引用', async () => {
  const findings = [{ summary: '确认交付时间', suggestions: [], sourceIds: ['v1'] }];
  const brief = { summary: '周五交付', sourceIds: ['v1'], suggestions: [] };
  const base = { now, period: '2026-12-28' };
  const clue = { topic: 'work', quote: note.text, sourceIds: [note.id], observation: '选择先验证' };
  const cases = [
    [{ ...base, kind: 'note', notes: [note] }, { ...review, profileClues: [clue],
      analysis: { title: '安排', tags: [], aliases: [], description: '进展' }, recommendations: [], targetTime: null }],
    [{ ...base, kind: 'day', stage: 'records', notes: [note] },
      { summary: '复核进展', sourceIds: ['v1'], observations: [],
        tools: { read_records: [], search_records: [], read_projects: [], read_profile: [], request_reanalysis: [] } }],
    [{ ...base, kind: 'day', stage: 'brief', findings },
      { ...brief, resolved: [], tools: { ask_user: [], read_tasks: [] } }],
    [{ ...base, kind: 'week', stage: 'progress', reviews: [{ ...findings[0], date: '2027-01-01', kind: 'day' }] },
      { summary: '本周进展', sourceIds: ['v1'], projects: [], tasks: [],
        tools: { read_records: [], search_records: [], read_projects: [], read_tasks: [], read_reviews: [] } }],
    [{ ...base, kind: 'week', stage: 'profile', profileClues: [{ ...clue, date: '2027-01-01' }] },
      { observations: [], questions: [], tools: { read_records: [{ id: 'v1', offset: 0 }], search_records: [], read_profile: [] } }],
    [{ ...base, kind: 'week', stage: 'brief', findings }, { ...brief, resolved: [], questions: [] }],
    [{ ...base, kind: 'week', stage: 'merge', merge: true, findings }, brief],
  ];
  for (const [packet, output] of cases) {
    const run = simulated((request, data) => {
      assert.equal(request.text.format.name, 'memory_' + packet.kind);
      assert.deepEqual(request.text.format.schema.required.toSorted(), Object.keys(output).toSorted());
      assert.deepEqual(data.findings, packet.findings);
      assert.deepEqual(data.profileClues, packet.profileClues);
      if (output.tools) {
        assert.deepEqual(request.text.format.schema.properties.tools.required.toSorted(), Object.keys(output.tools).toSorted());
      }
      return reply(output);
    });
    assert.deepEqual(await run(packet), output);
  }
});
