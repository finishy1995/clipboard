import { readFileSync } from 'node:fs';
import { z } from 'zod';

const kinds = ['ask', 'note', 'day', 'week', 'answer', 'project'] as const;
type Kind = typeof kinds[number];

const version = z.object({
  id: z.string().min(1), text: z.string(), target: z.string().nullish(),
});
const note = version.extend({
  capturedAt: z.string(), project: z.string().optional(), imageText: z.string().optional(),
  description: z.string().optional(),
});
const project = z.object({
  id: z.string().min(1), name: z.string(), description: z.string(), aliases: z.array(z.string()),
  status: z.enum(['active', 'paused', 'archived']),
});
const input = z.object({
  kind: z.enum(kinds),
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
  return { instructions, format, validate: z.fromJSONSchema(schema) };
}

export const protocols = new Map(kinds.map(kind => [kind, compile(kind)]));
export const projectSelectionPrompt = asset('select_projects.txt');

export function checkedReply(packet: Packet, text: string): string {
  try {
    const value = protocols.get(packet.kind)!.validate.parse(JSON.parse(text)) as Record<string, unknown>;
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
      if (!packet.extended && searches.length) return JSON.stringify({ searches, answer: '', sourceIds: [] });
      if (!(value.answer as string).trim()) throw new Error();
      value.searches = [];
    }
    if (packet.kind === 'note' && !packet.recommend) value.recommendations = [];
    return JSON.stringify(value);
  } catch {
    throw new Error('助理结果格式无效或引用了未读取的来源');
  }
}
