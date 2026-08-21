import { describe, expect, it } from 'vitest';
import { buildCodingFeed } from '../agent/workbench/codingWorkbenchViewModel';

const digest = 'a'.repeat(64);

function event(sequence: number, event_type: string, payload: Record<string, unknown>) {
  return {
    sequence,
    event_type,
    message: event_type,
    payload,
    payload_digest: digest,
    projection_sequence: sequence,
  };
}

describe('Coding Workbench feed projection', () => {
  it('folds assistant deltas into one continuous message and links the final turn', () => {
    const feed = buildCodingFeed([
      event(0, 'conversation.user.recorded.v1', {
        message_id: 'user-1', turn_id: 'turn-1', text: 'Inspect the project',
      }),
      event(1, 'conversation.assistant.delta.v1', {
        message_id: 'assistant-1', turn_id: 'turn-1', chunk_index: 0, text: 'I will ', completed: false,
      }),
      event(2, 'conversation.assistant.delta.v1', {
        message_id: 'assistant-1', turn_id: 'turn-1', chunk_index: 1, text: 'inspect it.', completed: false,
      }),
      event(3, 'conversation.assistant.completed.v1', {
        message_id: 'assistant-1', turn_id: 'turn-1', chunk_count: 2,
      }),
      event(4, 'conversation.turn.completed.v1', {
        turn_id: 'turn-1', final_message_id: 'assistant-1',
      }),
    ]);

    expect(feed).toHaveLength(2);
    expect(feed[0]).toMatchObject({ kind: 'message', role: 'user', text: 'Inspect the project' });
    expect(feed[1]).toMatchObject({
      kind: 'message', role: 'assistant', text: 'I will inspect it.', status: 'completed', final: true,
    });
  });

  it('keeps only the latest canonical plan as a structured feed block', () => {
    const feed = buildCodingFeed([
      event(0, 'workflow.plan.updated.v1', {
        plan_id: 'plan-1', steps: [{ step_id: 'one', text: 'Inspect', status: 'in_progress' }],
      }),
      event(1, 'workflow.plan.updated.v1', {
        plan_id: 'plan-1', steps: [
          { step_id: 'one', text: 'Inspect', status: 'completed' },
          { step_id: 'two', text: 'Implement', status: 'in_progress' },
        ],
      }),
    ]);

    expect(feed).toHaveLength(1);
    expect(feed[0]).toMatchObject({ kind: 'plan', sequence: 1 });
  });
});
