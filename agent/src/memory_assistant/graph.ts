import { AIMessage, HumanMessage, SystemMessage } from '@langchain/core/messages';
import type { BaseChatModel } from '@langchain/core/language_models/chat_models';
import { Annotation, END, MessagesAnnotation, START, StateGraph, type BaseCheckpointSaver } from '@langchain/langgraph';
import type { App } from '@mongodb-js/agent-engine-sdk-langgraph';
import { checkedReply, decode, protocols, type Packet } from './protocol.js';
import { selectEvidence, selectProjects } from './tools.js';

const State = Annotation.Root({
  ...MessagesAnnotation.spec,
  evidence: Annotation<Packet>(),
});

export function buildGraph(model: BaseChatModel, tools: ReturnType<App['getTools']>,
                           checkpointer?: BaseCheckpointSaver<number | string>, finish?: () => void) {
  function complete(reply: string) {
    finish?.();
    return { messages: [new AIMessage(reply)] };
  }

  return new StateGraph(State)
    .addNode('collect', async state => {
      const packet = decode(state.messages.at(-1)?.text ?? '');
      // A single selection pass. Additional database searches belong to the
      // owner process. Neither an unanswered question nor a review can suspend it.
      const evidence = packet.kind === 'ask' && !packet.selectProjects && !packet.extended
        ? await selectEvidence(packet, model, tools) : packet;
      return { evidence };
    })
    .addNode('respond', async ({ evidence }) => {
      if (evidence.selectProjects) return complete(await selectProjects(evidence, model));
      const { instructions, format } = protocols.get(evidence.kind)!;
      const options = {
        tags: ['langsmith:nostream'], response_format: format,
        reasoning: { effort: evidence.kind === 'ask' ? 'low' : 'medium' },
      };
      const result = await model.invoke([
        new SystemMessage(instructions), new HumanMessage(JSON.stringify(evidence)),
      ], options);
      return complete(checkedReply(evidence, result.text));
    })
    .addEdge(START, 'collect')
    .addEdge('collect', 'respond')
    .addEdge('respond', END)
    .compile({ checkpointer: checkpointer as BaseCheckpointSaver | undefined });
}
