import type { PiWorkbenchTimelineItem } from '../protocol/piClientProtocol';

export type CodingPlanStep = {
  step_id: string;
  text: string;
  status: 'pending' | 'in_progress' | 'completed';
};

export type CodingFeedItem =
  | {
    kind: 'message'; id: string; sequence: number; turnId: string;
    role: 'user' | 'assistant'; text: string; status: 'streaming' | 'completed'; final: boolean;
  }
  | { kind: 'plan'; id: string; sequence: number; steps: CodingPlanStep[] }
  | { kind: 'command'; id: string; sequence: number; command: string; state: 'running' | 'completed'; exitCode?: number }
  | { kind: 'test'; id: string; sequence: number; label: string; status: 'passed' | 'failed' | 'skipped'; summary: string }
  | { kind: 'activity'; id: string; sequence: number; label: string; detail?: string };

function text(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function number(value: unknown): number {
  return typeof value === 'number' && Number.isSafeInteger(value) ? value : 0;
}

export function buildCodingFeed(events: readonly PiWorkbenchTimelineItem[]): CodingFeedItem[] {
  const sorted = [...events].sort((left, right) => left.sequence - right.sequence);
  const feed: CodingFeedItem[] = [];
  const assistantById = new Map<string, Extract<CodingFeedItem, { kind: 'message' }>>();
  let latestPlan: Extract<CodingFeedItem, { kind: 'plan' }> | null = null;

  for (const event of sorted) {
    const payload = event.payload;
    if (event.event_type === 'conversation.user.recorded.v1') {
      feed.push({
        kind: 'message',
        id: text(payload.message_id),
        sequence: event.sequence,
        turnId: text(payload.turn_id),
        role: 'user',
        text: text(payload.text),
        status: 'completed',
        final: false,
      });
      continue;
    }
    if (event.event_type === 'conversation.assistant.delta.v1') {
      const messageId = text(payload.message_id);
      let message = assistantById.get(messageId);
      if (!message) {
        message = {
          kind: 'message', id: messageId, sequence: event.sequence,
          turnId: text(payload.turn_id), role: 'assistant', text: '', status: 'streaming', final: false,
        };
        assistantById.set(messageId, message);
        feed.push(message);
      }
      message.text += text(payload.text);
      continue;
    }
    if (event.event_type === 'conversation.assistant.completed.v1') {
      const message = assistantById.get(text(payload.message_id));
      if (message) message.status = 'completed';
      continue;
    }
    if (event.event_type === 'conversation.turn.completed.v1') {
      const message = assistantById.get(text(payload.final_message_id));
      if (message) {
        message.status = 'completed';
        message.final = true;
      }
      continue;
    }
    if (event.event_type === 'workflow.plan.updated.v1') {
      latestPlan = {
        kind: 'plan', id: text(payload.plan_id), sequence: event.sequence,
        steps: Array.isArray(payload.steps) ? payload.steps as CodingPlanStep[] : [],
      };
      continue;
    }
    if (event.event_type === 'command.started.v1' || event.event_type === 'command.completed.v1') {
      feed.push({
        kind: 'command', id: text(payload.command_id), sequence: event.sequence,
        command: text(payload.command),
        state: event.event_type === 'command.started.v1' ? 'running' : 'completed',
        ...(event.event_type === 'command.completed.v1' ? { exitCode: number(payload.exit_code) } : {}),
      });
      continue;
    }
    if (event.event_type === 'test.completed.v1') {
      feed.push({
        kind: 'test', id: text(payload.test_id), sequence: event.sequence,
        label: text(payload.label),
        status: payload.status as 'passed' | 'failed' | 'skipped',
        summary: text(payload.summary),
      });
      continue;
    }
    // Pre-cutover Pi sessions contain generic, already-sanitized public rows.
    // Keep those rows visible during migration instead of treating an unknown
    // event name as permission to invent a typed coding event.
    if (event.event_type === 'prompt' && event.message) {
      feed.push({
        kind: 'message', id: `legacy:${event.sequence}`, sequence: event.sequence,
        turnId: '', role: 'user', text: event.message, status: 'completed', final: false,
      });
      continue;
    }
    feed.push({
      kind: 'activity', id: `${event.sequence}:${event.event_type}`, sequence: event.sequence,
      label: event.message || event.event_type, detail: text(payload.detail) || undefined,
    });
  }
  if (latestPlan) feed.push(latestPlan);
  return feed.sort((left, right) => left.sequence - right.sequence);
}

export function mergeTimelineEvents(
  history: readonly PiWorkbenchTimelineItem[],
  live: readonly PiWorkbenchTimelineItem[],
): PiWorkbenchTimelineItem[] {
  const bySequence = new Map<number, PiWorkbenchTimelineItem>();
  [...history, ...live].forEach((event) => bySequence.set(event.sequence, event));
  return [...bySequence.values()].sort((left, right) => left.sequence - right.sequence);
}
