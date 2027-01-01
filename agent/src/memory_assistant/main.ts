import { pathToFileURL } from 'node:url';
import { ChatOpenAI } from '@langchain/openai';
import { App } from '@mongodb-js/agent-engine-sdk-langgraph';
import { buildGraph } from './graph.js';
import { registerTools } from './tools.js';

export const app = new App({ appName: 'memory-assistant' });
registerTools(app);

export const buildAgent = app.entrypoint(() => {
  const apiKey = process.env.LLM_API_KEY?.trim();
  if (!apiKey) throw new Error('未配置助理模型凭据');
  const model = app.llm(new ChatOpenAI({
    model: process.env.MEMORY_MODEL?.trim() || 'gpt-6.2-sol', apiKey, useResponsesApi: true,
    reasoning: { effort: 'low' }, modelKwargs: { store: false }, maxRetries: 1,
  }));
  return buildGraph(model, app.getTools(), app.checkpointer() ?? undefined, () => app.finishSession());
});

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) await app.run();
