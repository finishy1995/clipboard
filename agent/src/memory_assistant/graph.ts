import { AIMessage, HumanMessage, SystemMessage } from '@langchain/core/messages';
import type { BaseChatModel } from '@langchain/core/language_models/chat_models';
import { Annotation, END, MessagesAnnotation, START, StateGraph, type BaseCheckpointSaver } from '@langchain/langgraph';
import type { App } from '@mongodb-js/agent-engine-sdk-langgraph';
import { checkedReply, decode, protocols, type Packet } from './protocol.js';
import { selectEvidence, selectProjects } from './tools.js';

// Only numeric provider metadata goes back to the owner. Never use metering fields from model text.
function receipt(message: AIMessage) {
  const usage = message.usage_metadata;
  const detail = usage?.input_token_details;
  return {
    model: message.response_metadata.model_name, service_tier: message.response_metadata.service_tier,
    usage: usage?.total_tokens ? {
      input_tokens: usage.input_tokens, output_tokens: usage.output_tokens,
      input_tokens_details: { cached_tokens: detail?.cache_read, cache_write_tokens: detail?.cache_creation },
    } : undefined,
  };
}

const State = Annotation.Root({
  ...MessagesAnnotation.spec,
  evidence: Annotation<Packet>(),
  receipts: Annotation<ReturnType<typeof receipt>[]>(),
});

export function buildGraph(model: BaseChatModel, tools: ReturnType<App['getTools']>,
                           checkpointer?: BaseCheckpointSaver<number | string>, finish?: () => void) {
  return new StateGraph(State)
    .addNode('collect', async state => {
      const packet = decode(state.messages.at(-1)?.text ?? '');
      const receipts: ReturnType<typeof receipt>[] = [];
      const meter = (msg: AIMessage) => receipts.push(receipt(msg));
      const evidence = packet.kind === 'ask' && !packet.selectProjects && !packet.extended
        ? await selectEvidence(packet, model, tools, meter) : packet;
      return { evidence, receipts };
    })
    .addNode('respond', async ({ evidence, receipts }) => {
      const usage = [...receipts];
      const meter = (msg: AIMessage) => usage.push(receipt(msg));
      function complete(reply: string) {
        const text = evidence.includeUsage ? JSON.stringify({ ...JSON.parse(reply), _usage: usage }) : reply;
        finish?.();
        return { messages: [new AIMessage(text)] };
      }
      if (evidence.selectProjects) return complete(await selectProjects(evidence, model, meter));
      const { instructions, format } = protocols.get(evidence.kind)!;
      const options = {
        tags: ['langsmith:nostream'], response_format: format,
        reasoning: { effort: evidence.kind === 'ask' ? 'low' : 'medium' },
      };
      const result = await model.invoke([
        new SystemMessage(instructions), new HumanMessage(JSON.stringify(evidence)),
      ], options);
      meter(result);
      return complete(checkedReply(evidence, result.text));
    })
    .addEdge(START, 'collect')
    .addEdge('collect', 'respond')
    .addEdge('respond', END)
    .compile({ checkpointer: checkpointer as BaseCheckpointSaver | undefined });
}
