import { readFileSync } from 'node:fs';
import { z } from 'zod';

const kinds = ['ask', 'note', 'day', 'week', 'answer', 'project'] as const;
type Kind = typeof kinds[number];

const version = z.object({
  id: z.string().min(1), text: z.string(), target: z.string().nullish(),
  title: z.string().optional(), source: z.string().optional(), kind: z.string().optional(),
  projects: z.array(z.string()).optional(),
});
const note = version.extend({
  capturedAt: z.string(), project: z.string().optional(), imageText: z.string().optional(),
  edited: z.boolean().optional(), revisedAt: z.string().optional(), backfilled: z.boolean().optional(),
  analyzed: z.boolean().optional(),
  description: z.string().optional(),
});
const project = z.object({
  id: z.string().min(1), name: z.string(), description: z.string(), aliases: z.array(z.string()),
  status: z.enum(['active', 'paused', 'archived']), summary: z.string().optional(),
});
const profileItem = z.object({
  id: z.string().min(1), key: z.string().min(1),
  topic: z.enum(['identity', 'goal', 'work', 'life', 'preference', 'focus', 'term', 'other']),
  context: z.string(), value: z.string(), protected: z.boolean(), disabled: z.boolean(),
  revision: z.number().int().nonnegative(),
  basis: z.enum(['explicit', 'recent', 'inferred']).optional(), validUntil: z.string().nullish(),
  lastObservedAt: z.string().optional(), evidenceCount: z.number().int().optional(),
}).refine(row => !row.disabled || row.value === '');
const report = z.object({
  kind: z.enum(['day', 'week']), date: z.string(), summary: z.string(),
  suggestions: z.array(z.string()), sourceIds: z.array(z.string()),
});
const input = z.object({
  kind: z.enum(kinds),
  includeUsage: z.boolean().optional(),
  now: z.string().min(1),
  period: z.string().optional(),
  stage: z.enum(['records', 'progress', 'profile', 'brief', 'merge']).optional(),
  findings: z.array(z.object({ summary: z.string(), suggestions: z.array(z.string()), sourceIds: z.array(z.string()) })).optional(),
  nextWeek: z.string().optional(), missingDays: z.array(z.string()).optional(),
  reviews: z.array(report).optional(),
  profileClues: z.array(z.object({
    topic: z.string(), observation: z.string(), quote: z.string(), date: z.string(), sourceIds: z.array(z.string()),
  })).optional(),
  tomorrow: z.string().optional(), final: z.boolean().optional(),
  batch: z.string().optional(), merge: z.boolean().optional(),
  health: z.record(z.string(), z.number()).optional(),
  toolResults: z.array(z.object({
    records: z.array(version.extend({ offset: z.number(), more: z.boolean() })).optional(),
    limited: z.boolean().optional(), matches: z.array(note).optional(), reviews: z.array(report).optional(),
    tasks: z.array(z.object({ id: z.string(), reason: z.string(), sourceIds: z.array(z.string()) })).optional(),
    projects: z.array(z.object({ id: z.string(), name: z.string(), summary: z.string(), details: z.string() })).optional(),
    profile: z.array(profileItem).optional(),
  })).max(2).optional(),
  repair: z.object({
    versionId: z.string(), field: z.string(), reason: z.string(), sourceIds: z.array(z.string()), quote: z.string(),
    previous: z.object({ title: z.string().optional(), summary: z.string().optional(), aliases: z.array(z.string()).optional() }),
    evidence: z.array(version),
  }).optional(),
  notes: z.array(note).default([]),
  selectProjects: z.boolean().optional(),
  projectLimit: z.number().int().nonnegative().optional(),
  projects: z.array(project).default([]),
  projectDetails: z.array(project.extend({
    details: z.string(), summary: z.string(), lockedFields: z.array(z.string()), notes: z.array(note),
    sourceIds: z.array(z.string()).optional(),
  })).default([]),
  tasks: z.array(z.object({
    id: z.string(), title: z.string(), project: z.string(), status: z.string(), reason: z.string(),
    updatedAt: z.string().optional(), manual: z.boolean().optional(), sourceIds: z.array(z.string()).optional(),
  })).default([]),
  schedule: z.array(version).default([]),
  profile: z.array(z.string()).default([]),
  profileItems: z.array(profileItem).default([]),
  pending: z.array(z.object({ id: z.string(), question: z.string() })).default([]),
  context: z.array(z.string()).default([]),
  history: z.array(z.object({ question: z.string(), answer: z.string() })).optional(),
  question: z.string().trim().min(1).optional(),
  feedback: z.object({ question: z.string(), answer: z.string() }).optional(),
  extended: z.boolean().optional(),
  recommend: z.boolean().optional(),
});
export type Packet = z.infer<typeof input>;

export function decode(text: string): Packet {
  try {
    if (Buffer.byteLength(text) <= 2 * 1024 * 1024) {
      const packet = input.parse(JSON.parse(text));
      if (packet.selectProjects && packet.projectLimit === undefined) throw new Error();
      switch (packet.kind) {
        case 'ask': if (packet.question) return packet; break;
        case 'note': if (packet.notes.length) return packet; break;
        case 'answer': if (packet.feedback) return packet; break;
        case 'project': if (packet.context.some(text => text.trim())) return packet; break;
        case 'day':
        case 'week': if (packet.period) return packet; break;
      }
    }
  } catch {
    // Neither JSON.parse errors nor validator errors should expose input in logs.
  }
  throw new Error('助理输入缺少必要字段、格式无效或过长');
}

// The owner process uses the same files for the model's response contract.
function asset(name: string): string {
  return readFileSync(new URL('../../prompts/' + name, import.meta.url), 'utf8').trim();
}

const stages: Record<string, { fields: string[]; tools: string[]; prompt: string }> = JSON.parse(asset('stages.json'));

function compile(kind: Kind, step?: string) {
  const parts = kind === 'ask' || kind === 'day' ? [kind] : ['review', kind];
  let instructions = ['common', ...parts].map(name => asset(name + '.txt')).join('\n\n');
  const schema = JSON.parse(asset(kind === 'ask' ? 'ask.json' : 'review.json'));
  if (kind === 'day') {
    const { projects, tasks, questions, ...rest } = schema.properties;
    const tools = JSON.parse(asset('day.json'));
    tools.properties.ask_user = { ...questions, maxItems: 3 };
    schema.properties = { ...rest, tools };
    schema.required = Object.keys(schema.properties);
  }
  if (kind === 'week') {
    const fields = schema.properties;
    fields.tools = JSON.parse(asset('week.json'));
    schema.required.push('tools');
    fields.questions.maxItems = 2;
    fields.observations.maxItems = 3;
    const entry = fields.observations.items;
    entry.properties.basis = { type: 'string', enum: ['explicit', 'recent', 'inferred'] };
    entry.properties.quotes = { type: 'array', maxItems: 12, items: { type: 'string', maxLength: 400 } };
    entry.required.push('basis', 'quotes');
  }
  if (kind === 'note' || kind === 'answer') {
    const extra = JSON.parse(asset(kind + '.json'));
    Object.assign(schema.properties, extra.properties);
    schema.required.push(...extra.required);
  }
  if (step) {
    const spec = stages[step];
    instructions = [asset('common.txt'), asset('stage.txt'), spec.prompt].join('\n\n');
    schema.required = spec.fields;
    schema.properties = Object.fromEntries(spec.fields.map(k => [k, schema.properties[k]]));
    if (spec.tools.length) {
      const tools = schema.properties.tools;
      tools.required = spec.tools;
      tools.properties = Object.fromEntries(spec.tools.map(k => [k, tools.properties[k]]));
    }
  }
  const format = { type: 'json_schema', json_schema: { name: 'memory_' + kind, strict: true, schema } };
  const validate = z.fromJSONSchema(schema);
  const field = kind === 'ask' ? 'profileChanges' : 'observations';
  const changes = schema.properties[field];
  const entry = changes && z.fromJSONSchema(changes.items);
  function parse(text: string) {
    const raw = JSON.parse(text);
    // A malformed suggestion should not discard an otherwise useful answer.
    const rows = raw[field];
    if (changes && rows !== undefined) {
      raw[field] = Array.isArray(rows) && rows.length <= changes.maxItems
        ? rows.filter(row => entry!.safeParse(row).success) : [];
    }
    return validate.parse(raw) as Record<string, unknown>;
  }
  return { instructions, format, field: changes ? field : undefined, parse };
}

export const protocols = new Map(kinds.map(kind => [kind, compile(kind)]));
export const projectSelectionPrompt = asset('select_projects.txt');

const staged = new Map(Object.keys(stages).filter(key => key !== 'merge').map(key =>
  [key, compile(key.startsWith('week.') ? 'week' : 'day', key)]));
for (const kind of ['day', 'week'] as const) staged.set(kind + '.merge', compile(kind, 'merge'));
export function protocolFor(packet: Packet) {
  if (!packet.stage) return protocols.get(packet.kind)!;
  const key = packet.kind + '.' + packet.stage;
  const protocol = staged.get(key);
  if (!protocol || !['day', 'week'].includes(packet.kind)) throw new Error('回顾步骤无效');
  return protocol;
}

type ProfileUpdate = Pick<z.infer<typeof profileItem>, 'id' | 'key' | 'context' | 'value'> &
  ({ action: 'set' | 'disable'; quote: string } | { sourceIds: string[] });

function profileUpdates(packet: Packet, updates: ProfileUpdate[], ids: Set<string>) {
  const items = [...packet.profileItems, ...(packet.toolResults ?? []).flatMap(batch => batch.profile ?? [])];
  const known = new Map(items.map(item => [item.id, item]));
  const keys = new Set(items.map(item => item.key));
  return updates.filter(update => {
    const { id, key, context, value } = update;
    const item = known.get(id);
    if (id ? item?.key !== key : keys.has(key)) return false;
    if (updates.some(other => other !== update && other.key === key)) return false;
    if ('quote' in update) {
      if (update.quote.trim().length < 3 || !packet.question?.includes(update.quote)) return false;
      if (update.action === 'disable') return !!item && !item.disabled && value === '';
    } else {
      if (packet.kind === 'project' || item?.protected || item?.disabled) return false;
      if (packet.kind !== 'answer' && !update.sourceIds.length) return false;
      if (update.sourceIds.some(source => !ids.has(source))) return false;
    }
    return !!context.trim() && !!value.trim();
  });
}

export function checkedReply(packet: Packet, text: string): string {
  try {
    const { field, parse } = protocolFor(packet);
    const value = parse(text);
    const ids = new Set([...packet.notes, ...packet.schedule].map(row => row.id));
    for (const f of packet.findings ?? []) for (const id of f.sourceIds) ids.add(id);
    if (packet.kind === 'ask') {
      for (const project of packet.projectDetails) {
        for (const note of project.notes) ids.add(note.id);
      }
    }
    if (packet.kind === 'week') {
      for (const row of [...packet.reviews ?? [], ...packet.profileClues ?? [], ...packet.projectDetails, ...packet.tasks]) {
        for (const id of row.sourceIds ?? []) ids.add(id);
      }
      for (const batch of packet.toolResults ?? []) {
        for (const record of batch.records ?? []) ids.add(record.id);
      }
    }
    if (packet.kind === 'note') {
      const clues = value.profileClues as { sourceIds: string[]; quote: string }[];
      value.profileClues = packet.repair ? [] : clues.filter(clue =>
        clue.sourceIds.length === 1 && clue.sourceIds[0] === packet.notes[0].id &&
        clue.quote.trim() && packet.notes[0].text.includes(clue.quote));
    }
    const groups = ['projects', 'questions', 'tasks'].flatMap(key =>
      (value[key] ?? []) as Record<string, unknown>[]);
    if (packet.kind === 'day' && value.tools) {
      const tools = value.tools as Record<string, Record<string, unknown>[]>;
      groups.push(...(tools.ask_user ?? []), ...(tools.request_reanalysis ?? []));
    }
    if ([value, ...groups].some(row => ((row.sourceIds ?? []) as string[]).some(id => !ids.has(id)))) {
      throw new Error();
    }
    if (packet.kind === 'ask') {
      const searches = (value.searches as string[]).map(s => s.trim()).filter(s => s && s.length <= 30);
      if (!packet.extended && searches.length) {
        return JSON.stringify({ searches, answer: '', sourceIds: [], profileChanges: [] });
      }
      if (!(value.answer as string).trim()) throw new Error();
      if (searches.length) value.profileChanges = [];
      value.searches = [];
    }
    if (field) value[field] = profileUpdates(packet, value[field] as ProfileUpdate[], ids);
    if (packet.kind === 'note' && !packet.recommend) value.recommendations = [];
    return JSON.stringify(value);
  } catch {
    throw new Error('助理结果格式无效或引用了未读取的来源');
  }
}
