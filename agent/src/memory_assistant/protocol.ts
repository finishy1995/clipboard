import { readFileSync } from 'node:fs';
import { z } from 'zod';

const kinds = ['ask', 'note', 'day', 'week', 'answer', 'project'] as const;
type Kind = typeof kinds[number];

const version = z.object({
  id: z.string().min(1), text: z.string(), target: z.string().nullish(),
});
const note = version.extend({
  capturedAt: z.string(), project: z.string().optional(), projects: z.array(z.string()).optional(), imageText: z.string().optional(),
  description: z.string().optional(),
});
const project = z.object({
  id: z.string().min(1), name: z.string(), description: z.string(), aliases: z.array(z.string()),
  status: z.enum(['active', 'paused', 'archived']),
});
const profileItem = z.object({
  id: z.string().min(1), key: z.string().min(1),
  topic: z.enum(['identity', 'goal', 'work', 'life', 'preference', 'focus', 'term', 'other']),
  context: z.string(), value: z.string(), protected: z.boolean(), disabled: z.boolean(),
  revision: z.number().int().nonnegative(),
}).refine(row => !row.disabled || row.value === '');
const input = z.object({
  kind: z.enum(kinds),
  includeUsage: z.boolean().optional(),
  now: z.string().min(1),
  period: z.string().optional(),
  notes: z.array(note).default([]),
  selectProjects: z.boolean().optional(),
  projectLimit: z.number().int().nonnegative().optional(),
  projects: z.array(project).default([]),
  projectDetails: z.array(project.extend({
    details: z.string(), summary: z.string(), lockedFields: z.array(z.string()), notes: z.array(note),
  })).default([]),
  tasks: z.array(z.object({
    id: z.string(), title: z.string(), project: z.string(), status: z.string(), reason: z.string(),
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

function compile(kind: Kind) {
  const parts = kind === 'ask' ? ['ask'] : ['review', kind];
  const instructions = ['common', ...parts].map(name => asset(name + '.txt')).join('\n\n');
  const schema = JSON.parse(asset(parts[0] + '.json'));
  if (kind === 'note' || kind === 'answer') {
    const extra = JSON.parse(asset(kind + '.json'));
    Object.assign(schema.properties, extra.properties);
    schema.required.push(...extra.required);
  }
  const format = { type: 'json_schema', json_schema: { name: 'memory_' + kind, strict: true, schema } };
  const validate = z.fromJSONSchema(schema);
  const field = kind === 'ask' ? 'profileChanges' : 'observations';
  const changes = schema.properties[field];
  const entry = z.fromJSONSchema(changes.items);
  function parse(text: string) {
    const raw = JSON.parse(text);
    // A malformed suggestion should not discard an otherwise useful answer.
    const rows = raw[field];
    if (rows !== undefined) {
      raw[field] = Array.isArray(rows) && rows.length <= changes.maxItems
        ? rows.filter(row => entry.safeParse(row).success) : [];
    }
    return validate.parse(raw) as Record<string, unknown>;
  }
  return { instructions, format, field, parse };
}

export const protocols = new Map(kinds.map(kind => [kind, compile(kind)]));
export const projectSelectionPrompt = asset('select_projects.txt');

type ProfileUpdate = Pick<z.infer<typeof profileItem>, 'id' | 'key' | 'context' | 'value'> &
  ({ action: 'set' | 'disable'; quote: string } | { sourceIds: string[] });

function profileUpdates(packet: Packet, updates: ProfileUpdate[], ids: Set<string>) {
  const known = new Map(packet.profileItems.map(item => [item.id, item]));
  const keys = new Set(packet.profileItems.map(item => item.key));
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
    const { field, parse } = protocols.get(packet.kind)!;
    const value = parse(text);
    const ids = new Set([...packet.notes, ...packet.schedule].map(row => row.id));
    if (packet.kind === 'ask') {
      for (const project of packet.projectDetails) {
        for (const note of project.notes) ids.add(note.id);
      }
    }
    const groups = ['projects', 'questions', 'tasks'].flatMap(key =>
      (value[key] ?? []) as Record<string, unknown>[]);
    if ([value, ...groups].some(row => (row.sourceIds as string[]).some(id => !ids.has(id)))) {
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
    value[field] = profileUpdates(packet, value[field] as ProfileUpdate[], ids);
    if (packet.kind === 'note' && !packet.recommend) value.recommendations = [];
    return JSON.stringify(value);
  } catch {
    throw new Error('助理结果格式无效或引用了未读取的来源');
  }
}
