export const PI_CLIENT_PROTOCOL_VERSION = 'agent.client.v2' as const;
export const PI_WORKBENCH_PROJECTION_VERSION = 'agent.pi.workbench.projection.v2' as const;
export const MAX_PI_CLIENT_FRAME_BYTES = 1_048_576;
export const MAX_PI_WORKBENCH_TIMELINE_PAYLOAD_BYTES = 16_384;
export const MAX_PI_WORKBENCH_TIMELINE_BYTES = 524_288;
export const PI_CLIENT_COMMAND_KINDS = [
  'session.create',
  'session.bind',
  'prompt',
  'approval',
  'steering',
  'follow_up',
  'cancel',
  'branch',
  'compaction',
  'diagnostics',
] as const;

export type PiClientCommandKind = (typeof PI_CLIENT_COMMAND_KINDS)[number];
export type PiClientFrameType =
  | 'client.hello'
  | 'client.heartbeat'
  | 'client.ack'
  | 'client.resync'
  | 'client.command'
  | 'server.snapshot'
  | 'server.events'
  | 'server.receipt'
  | 'server.backpressure'
  | 'server.terminal';

export interface PiClientFrame<TPayload extends Record<string, unknown> = Record<string, unknown>> {
  schema_version: typeof PI_CLIENT_PROTOCOL_VERSION;
  type: PiClientFrameType;
  frame_id: string;
  generation: string;
  session_id: string | null;
  workspace_id: string;
  sent_at: string;
  payload: TPayload;
}

export interface PiClientCommandPayload extends Record<string, unknown> {
  command_id: string;
  idempotency_key: string;
  kind: PiClientCommandKind;
  data: Record<string, unknown>;
}

export interface PiClientSnapshotPayload extends Record<string, unknown> {
  sequence: number;
  projection_schema_version: typeof PI_WORKBENCH_PROJECTION_VERSION;
  state: PiWorkbenchProjection;
  state_digest: string;
}

export type PiWorkbenchStatus =
  | 'idle' | 'running' | 'waiting_permission' | 'waiting_approval'
  | 'verifying' | 'repairing' | 'needs_manual_review' | 'interrupted'
  | 'completed' | 'failed';

export interface PiWorkbenchAvailability extends Record<string, unknown> {
  availability: 'available' | 'unavailable';
}

export interface PiWorkbenchPendingApproval extends Record<string, unknown> {
  part_id: string;
  allowed_decisions: ['approve', 'reject'];
  tool: { name: string; summary: string };
}

export interface PiWorkbenchTimelineItem extends Record<string, unknown> {
  sequence: number;
  event_type: string;
  message: string;
  payload: Record<string, unknown>;
  payload_digest: string;
  projection_sequence: number;
}

export interface PiWorkbenchProjection extends Record<string, unknown> {
  schema_version: typeof PI_WORKBENCH_PROJECTION_VERSION;
  status: PiWorkbenchStatus;
  terminal: { status: 'completed' | 'failed' | 'interrupted' | 'needs_manual_review'; reason_code: string } | null;
  recovery: PiWorkbenchAvailability;
  timeline: {
    availability: 'available';
    cursor: number;
    before_sequence: number | null;
    truncated: boolean;
    items: PiWorkbenchTimelineItem[];
  };
  pending_approval: PiWorkbenchPendingApproval | null;
  queues: { steering: []; follow_up: [] };
  session_tree: PiWorkbenchAvailability;
  compaction: PiWorkbenchAvailability;
  goal: PiWorkbenchAvailability;
  context: PiWorkbenchAvailability;
  provenance: PiWorkbenchAvailability;
}

export interface PiClientEvent {
  sequence: number;
  event_type: string;
  message: string;
  payload: Record<string, unknown>;
  payload_digest: string;
  projection_sequence: number;
}

export interface PiClientEventsPayload extends Record<string, unknown> {
  from_sequence: number;
  to_sequence: number;
  projection_digest: string;
  events: PiClientEvent[];
}

export interface PiClientReceiptPayload extends Record<string, unknown> {
  command_id: string;
  idempotency_key: string;
  kind: PiClientCommandKind;
  state: 'completed' | 'failed';
  duplicate: boolean;
  result: Record<string, unknown>;
  error_code?: string | null;
}

export class PiClientProtocolError extends Error {
  constructor(message = 'agent.client.v2 frame violates its strict contract') {
    super(message);
    this.name = 'PiClientProtocolError';
  }
}

const FRAME_TYPES = new Set<PiClientFrameType>([
  'client.hello',
  'client.heartbeat',
  'client.ack',
  'client.resync',
  'client.command',
  'server.snapshot',
  'server.events',
  'server.receipt',
  'server.backpressure',
  'server.terminal',
]);
const COMMAND_KINDS = new Set<string>(PI_CLIENT_COMMAND_KINDS);
export const CODING_WORKBENCH_EVENT_TYPES = new Set([
  'conversation.user.recorded.v1',
  'conversation.assistant.delta.v1',
  'conversation.assistant.completed.v1',
  'conversation.turn.completed.v1',
  'workflow.plan.updated.v1',
  'command.started.v1',
  'command.completed.v1',
  'test.completed.v1',
  'workspace.diff.changed.v1',
  'workspace.git.changed.v1',
]);
const ID = /^[A-Za-z0-9._:-]{1,200}$/;
const DIGEST = /^[0-9a-f]{64}$/;
const UTC = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?Z$/;
const SECRET_KEYS = new Set([
  'api_key', 'apikey', 'authorization', 'bearer', 'credential', 'password',
  'provider_secret', 'runtime_token', 'secret', 'token', 'ticket', 'ticket_digest',
]);

function fail(): never {
  throw new PiClientProtocolError();
}

function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) fail();
  return value as Record<string, unknown>;
}

function exact(value: Record<string, unknown>, required: string[], optional: string[] = []): void {
  const allowed = new Set([...required, ...optional]);
  if (required.some((key) => !(key in value)) || Object.keys(value).some((key) => !allowed.has(key))) fail();
}

function id(value: unknown): asserts value is string {
  if (typeof value !== 'string' || !ID.test(value)) fail();
}

function digest(value: unknown): asserts value is string {
  if (typeof value !== 'string' || !DIGEST.test(value)) fail();
}

function sequence(value: unknown): asserts value is number {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0) fail();
}

function boundedText(value: unknown, maxBytes = 65_536): asserts value is string {
  if (typeof value !== 'string' || !value || new TextEncoder().encode(value).byteLength > maxBytes) fail();
}

function utcTimestamp(value: unknown): asserts value is string {
  if (typeof value !== 'string') fail();
  const match = UTC.exec(value);
  if (!match) fail();
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const hour = Number(match[4]);
  const minute = Number(match[5]);
  const second = Number(match[6]);
  if (second > 59) fail();
  const date = new Date(Date.UTC(year, month - 1, day, hour, minute, second));
  if (
    date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 ||
    date.getUTCDate() !== day || date.getUTCHours() !== hour ||
    date.getUTCMinutes() !== minute || date.getUTCSeconds() !== second
  ) fail();
}

function safeJson(value: unknown): void {
  if (value === null || typeof value === 'boolean') return;
  if (typeof value === 'number') {
    if (!Number.isFinite(value) || (Number.isInteger(value) && !Number.isSafeInteger(value))) fail();
    return;
  }
  if (typeof value === 'string') return;
  if (Array.isArray(value)) {
    value.forEach(safeJson);
    return;
  }
  const record = object(value);
  for (const [key, nested] of Object.entries(record)) {
    if (SECRET_KEYS.has(key.toLowerCase().replace(/-/g, '_'))) fail();
    safeJson(nested);
  }
}

function commandData(kind: PiClientCommandKind, value: unknown): void {
  const data = object(value);
  if (kind === 'session.create') {
    exact(data, [], ['title', 'agent_id', 'task_mode', 'provider', 'model', 'autonomy_mode', 'enabled_skill_sources']);
    if ((data.agent_id ?? 'build') !== 'build' || (data.task_mode ?? 'build') !== 'build') fail();
  } else if (kind === 'session.bind') {
    exact(data, []);
  } else if (kind === 'prompt') {
    exact(data, ['content'], ['active_context', 'explicit_context', 'scope_paths', 'scope_notes', 'clear_scope']);
    boundedText(data.content);
  } else if (kind === 'approval') {
    exact(data, ['part_id', 'approved']);
    boundedText(data.part_id, 200);
    if (typeof data.approved !== 'boolean') fail();
  } else if (kind === 'steering' || kind === 'follow_up') {
    exact(data, ['text']);
    boundedText(data.text);
  } else if (kind === 'cancel') {
    exact(data, [], ['reason']);
    if ('reason' in data && data.reason !== 'user') fail();
  } else if (kind === 'branch') {
    exact(data, ['target_id'], ['summarize', 'custom_instructions']);
    boundedText(data.target_id, 200);
    if ('summarize' in data && typeof data.summarize !== 'boolean') fail();
    if ('custom_instructions' in data) boundedText(data.custom_instructions);
  } else if (kind === 'compaction') {
    exact(data, [], ['custom_instructions']);
    if ('custom_instructions' in data) boundedText(data.custom_instructions);
  } else if (kind === 'diagnostics') {
    exact(data, ['reports']);
    if (!Array.isArray(data.reports) || data.reports.length < 1 || data.reports.length > 32) fail();
    data.reports.forEach((raw) => {
      const report = object(raw);
      exact(report, ['sessionId'], [
        'version', 'protocolVersion', 'unknownEvents', 'parseFailures', 'reconnects',
        'recoveryRequested', 'recoverySucceeded', 'recoveryFailed', 'attentionByKind', 'updatedAt',
      ]);
      boundedText(report.sessionId, 200);
      if ('protocolVersion' in report && report.protocolVersion !== PI_CLIENT_PROTOCOL_VERSION) fail();
      for (const key of [
        'version', 'unknownEvents', 'parseFailures', 'reconnects', 'recoveryRequested',
        'recoverySucceeded', 'recoveryFailed',
      ]) {
        if (key in report) sequence(report[key]);
      }
      if ('attentionByKind' in report) {
        const attention = object(report.attentionByKind);
        Object.values(attention).forEach(sequence);
      }
      if ('updatedAt' in report) utcTimestamp(report.updatedAt);
    });
  } else fail();
  safeJson(data);
}

const ABSOLUTE_HOST_PATH = /(?:[A-Za-z]:[\\/][^\s"']+|\\\\[^\\\s"']+\\[^\s"']+|\/(?:Users|home|var|tmp|etc|workspace)\/[^\s"']+)/;

function publicSafeJson(value: unknown): void {
  if (typeof value === 'string') {
    if (ABSOLUTE_HOST_PATH.test(value)) fail();
    return;
  }
  if (Array.isArray(value)) {
    value.forEach(publicSafeJson);
    return;
  }
  if (value !== null && typeof value === 'object') {
    const record = object(value);
    for (const [key, nested] of Object.entries(record)) {
      const normalized = key.toLowerCase().replace(/-/g, '_');
      if (SECRET_KEYS.has(normalized) || normalized.includes('reasoning')) fail();
      publicSafeJson(nested);
    }
    return;
  }
  safeJson(value);
}

export function decodeCodingWorkbenchEvent(
  eventType: string,
  value: unknown,
): { type: string; payload: Record<string, unknown> } {
  if (!CODING_WORKBENCH_EVENT_TYPES.has(eventType)) fail();
  const payload = object(value);
  publicSafeJson(payload);

  if (eventType === 'conversation.user.recorded.v1') {
    exact(payload, ['message_id', 'turn_id', 'text']);
    id(payload.message_id); id(payload.turn_id); boundedText(payload.text, 10_000);
  } else if (eventType === 'conversation.assistant.delta.v1') {
    exact(payload, ['message_id', 'turn_id', 'chunk_index', 'text', 'completed']);
    id(payload.message_id); id(payload.turn_id); sequence(payload.chunk_index);
    boundedText(payload.text, 10_000);
    if (payload.completed !== false) fail();
  } else if (eventType === 'conversation.assistant.completed.v1') {
    exact(payload, ['message_id', 'turn_id', 'chunk_count']);
    id(payload.message_id); id(payload.turn_id); sequence(payload.chunk_count);
  } else if (eventType === 'conversation.turn.completed.v1') {
    exact(payload, ['turn_id', 'final_message_id']);
    id(payload.turn_id); id(payload.final_message_id);
  } else if (eventType === 'workflow.plan.updated.v1') {
    exact(payload, ['plan_id', 'steps']); id(payload.plan_id);
    if (!Array.isArray(payload.steps) || payload.steps.length > 12) fail();
    let active = 0;
    payload.steps.forEach((raw) => {
      const step = object(raw); exact(step, ['step_id', 'text', 'status']);
      id(step.step_id); boundedText(step.text, 10_000);
      if (!['pending', 'in_progress', 'completed'].includes(String(step.status))) fail();
      if (step.status === 'in_progress') active += 1;
    });
    if (active > 1) fail();
  } else if (eventType === 'command.started.v1' || eventType === 'command.completed.v1') {
    exact(
      payload,
      eventType === 'command.completed.v1'
        ? ['command_id', 'command', 'cwd_label', 'exit_code', 'duration_ms']
        : ['command_id', 'command', 'cwd_label'],
    );
    id(payload.command_id); boundedText(payload.command, 10_000); boundedText(payload.cwd_label, 500);
    if (eventType === 'command.completed.v1') {
      sequence(payload.exit_code); sequence(payload.duration_ms);
    }
  } else if (eventType === 'test.completed.v1') {
    exact(payload, ['test_id', 'label', 'status', 'duration_ms', 'summary']);
    id(payload.test_id); boundedText(payload.label, 10_000); sequence(payload.duration_ms);
    boundedText(payload.summary, 10_000);
    if (!['passed', 'failed', 'skipped'].includes(String(payload.status))) fail();
  } else if (eventType === 'workspace.diff.changed.v1') {
    exact(payload, ['revision', 'files', 'truncated']); id(payload.revision);
    if (typeof payload.truncated !== 'boolean' || !Array.isArray(payload.files) || payload.files.length > 500) fail();
    payload.files.forEach((raw) => {
      const file = object(raw); exact(file, ['path', 'status', 'additions', 'deletions']);
      boundedText(file.path, 1_000); sequence(file.additions); sequence(file.deletions);
      if (!['added', 'modified', 'deleted', 'renamed', 'untracked'].includes(String(file.status))) fail();
    });
  } else {
    exact(payload, ['branch', 'ahead', 'behind', 'dirty']); boundedText(payload.branch, 500);
    sequence(payload.ahead); sequence(payload.behind);
    if (typeof payload.dirty !== 'boolean') fail();
  }
  if (jsonBytes(payload) > MAX_PI_WORKBENCH_TIMELINE_PAYLOAD_BYTES) fail();
  return { type: eventType, payload };
}

function jsonBytes(value: unknown): number {
  let encoded: string;
  try {
    encoded = JSON.stringify(value);
  } catch {
    return fail();
  }
  return new TextEncoder().encode(encoded).byteLength;
}

function availability(value: unknown): void {
  const partition = object(value);
  exact(partition, ['availability']);
  if (!['available', 'unavailable'].includes(String(partition.availability))) fail();
}

function workbenchProjection(value: unknown): void {
  const projection = object(value);
  exact(projection, [
    'schema_version', 'status', 'terminal', 'recovery', 'timeline', 'pending_approval',
    'queues', 'session_tree', 'compaction', 'goal', 'context', 'provenance',
  ]);
  if (projection.schema_version !== PI_WORKBENCH_PROJECTION_VERSION) fail();
  if (![
    'idle', 'running', 'waiting_permission', 'waiting_approval', 'verifying', 'repairing',
    'needs_manual_review', 'interrupted', 'completed', 'failed',
  ].includes(String(projection.status))) fail();
  if (projection.terminal !== null) {
    const terminal = object(projection.terminal);
    exact(terminal, ['status', 'reason_code']);
    if (!['completed', 'failed', 'interrupted', 'needs_manual_review'].includes(String(terminal.status))) fail();
    boundedText(terminal.reason_code, 100);
  }
  availability(projection.recovery);
  const timeline = object(projection.timeline);
  exact(timeline, ['availability', 'cursor', 'before_sequence', 'truncated', 'items']);
  if (timeline.availability !== 'available' || typeof timeline.cursor !== 'number' || !Number.isSafeInteger(timeline.cursor) || timeline.cursor < -1) fail();
  const cursor = timeline.cursor;
  const beforeSequence = timeline.before_sequence === null
    ? null
    : typeof timeline.before_sequence === 'number' && Number.isSafeInteger(timeline.before_sequence) && timeline.before_sequence >= 0
      ? timeline.before_sequence
      : fail();
  if (typeof timeline.truncated !== 'boolean' || !Array.isArray(timeline.items) || timeline.items.length > 32 || timeline.truncated !== (beforeSequence !== null)) fail();
  const items = timeline.items;
  let priorSequence = -1;
  items.forEach((raw) => {
    const item = object(raw);
    exact(item, ['sequence', 'event_type', 'message', 'payload', 'payload_digest', 'projection_sequence']);
    sequence(item.sequence); sequence(item.projection_sequence); digest(item.payload_digest);
    boundedText(item.event_type, 200); boundedText(item.message, 10_000);
    object(item.payload); publicSafeJson(item.payload);
    if (CODING_WORKBENCH_EVENT_TYPES.has(String(item.event_type))) {
      decodeCodingWorkbenchEvent(String(item.event_type), item.payload);
    }
    if (jsonBytes(item.payload) > MAX_PI_WORKBENCH_TIMELINE_PAYLOAD_BYTES) fail();
    if (item.sequence <= priorSequence || item.sequence > cursor || item.projection_sequence !== item.sequence) fail();
    priorSequence = item.sequence as number;
  });
  if (beforeSequence !== null && (items.length === 0 || beforeSequence >= (items[0] as Record<string, number>).sequence!)) fail();
  if (jsonBytes(timeline) > MAX_PI_WORKBENCH_TIMELINE_BYTES) fail();
  if (projection.pending_approval !== null) {
    const pending = object(projection.pending_approval);
    exact(pending, ['part_id', 'allowed_decisions', 'tool']);
    id(pending.part_id);
    if (!Array.isArray(pending.allowed_decisions) || pending.allowed_decisions.length !== 2 || pending.allowed_decisions[0] !== 'approve' || pending.allowed_decisions[1] !== 'reject') fail();
    const tool = object(pending.tool);
    exact(tool, ['name', 'summary']);
    boundedText(tool.name, 200); boundedText(tool.summary, 10_000);
  }
  const queues = object(projection.queues);
  exact(queues, ['steering', 'follow_up']);
  if (!Array.isArray(queues.steering) || queues.steering.length !== 0 || !Array.isArray(queues.follow_up) || queues.follow_up.length !== 0) fail();
  availability(projection.session_tree); availability(projection.compaction);
  availability(projection.goal); availability(projection.context); availability(projection.provenance);
  safeJson(projection);
}

function validatePayload(type: PiClientFrameType, raw: unknown, sessionId: string | null): void {
  const payload = object(raw);
  if (type === 'client.hello') {
    exact(payload, ['client_id'], ['last_sequence', 'projection_digest']);
    id(payload.client_id);
    if ('last_sequence' in payload) sequence(payload.last_sequence);
    if ('projection_digest' in payload) digest(payload.projection_digest);
    if (('last_sequence' in payload) !== ('projection_digest' in payload)) fail();
  } else if (type === 'client.heartbeat') {
    exact(payload, ['heartbeat_id']); id(payload.heartbeat_id);
  } else if (type === 'client.ack') {
    exact(payload, ['through_sequence', 'projection_digest']);
    sequence(payload.through_sequence); digest(payload.projection_digest);
  } else if (type === 'client.resync') {
    exact(payload, ['reason'], ['cursor', 'projection_digest']);
    if (!['initial', 'gap', 'invalid_cursor', 'queue_overflow', 'digest_mismatch'].includes(String(payload.reason))) fail();
    if ('cursor' in payload) sequence(payload.cursor);
    if ('projection_digest' in payload) digest(payload.projection_digest);
  } else if (type === 'client.command') {
    exact(payload, ['command_id', 'idempotency_key', 'kind', 'data']);
    id(payload.command_id); id(payload.idempotency_key);
    if (typeof payload.kind !== 'string' || !COMMAND_KINDS.has(payload.kind)) fail();
    if (payload.kind === 'session.create' ? sessionId !== null : sessionId === null) fail();
    commandData(payload.kind as PiClientCommandKind, payload.data);
  } else if (type === 'server.snapshot') {
    exact(payload, ['sequence', 'projection_schema_version', 'state', 'state_digest']);
    if (payload.sequence !== -1) sequence(payload.sequence);
    digest(payload.state_digest); workbenchProjection(payload.state);
    if ((payload.state as Record<string, unknown>).timeline === undefined || ((payload.state as { timeline: { cursor: number } }).timeline.cursor !== payload.sequence)) fail();
    if (payload.projection_schema_version !== PI_WORKBENCH_PROJECTION_VERSION) fail();
  } else if (type === 'server.events') {
    exact(payload, ['from_sequence', 'to_sequence', 'projection_digest', 'events']);
    sequence(payload.from_sequence); sequence(payload.to_sequence); digest(payload.projection_digest);
    if (!Array.isArray(payload.events) || payload.events.length < 1 || payload.events.length > 128) fail();
    payload.events.forEach((rawEvent, index) => {
      const event = object(rawEvent);
      exact(event, ['sequence', 'event_type', 'message', 'payload', 'payload_digest', 'projection_sequence']);
      sequence(event.sequence); sequence(event.projection_sequence); digest(event.payload_digest);
      boundedText(event.event_type, 200);
      if (typeof event.message !== 'string' || new TextEncoder().encode(event.message).byteLength > 10_000) fail();
      object(event.payload); publicSafeJson(event.payload);
      if (CODING_WORKBENCH_EVENT_TYPES.has(String(event.event_type))) {
        decodeCodingWorkbenchEvent(String(event.event_type), event.payload);
      }
      if (jsonBytes(event.payload) > MAX_PI_WORKBENCH_TIMELINE_PAYLOAD_BYTES) fail();
      if (event.sequence !== (payload.from_sequence as number) + index) fail();
    });
    if ((payload.events[payload.events.length - 1] as Record<string, unknown>).sequence !== payload.to_sequence) fail();
  } else if (type === 'server.receipt') {
    exact(payload, ['command_id', 'idempotency_key', 'kind', 'state', 'duplicate', 'result'], ['error_code']);
    id(payload.command_id); id(payload.idempotency_key);
    if (typeof payload.kind !== 'string' || !COMMAND_KINDS.has(payload.kind)) fail();
    if (!['completed', 'failed'].includes(String(payload.state)) || typeof payload.duplicate !== 'boolean') fail();
    object(payload.result);
    if (payload.error_code !== undefined && payload.error_code !== null) boundedText(payload.error_code, 100);
  } else if (type === 'server.backpressure') {
    exact(payload, ['code', 'acknowledged_sequence', 'max_unacknowledged', 'retryable']);
    if (!['slow_consumer', 'queue_overflow'].includes(String(payload.code))) fail();
    sequence(payload.acknowledged_sequence); sequence(payload.max_unacknowledged);
    if ((payload.max_unacknowledged as number) < 1 || (payload.max_unacknowledged as number) > 1024 || typeof payload.retryable !== 'boolean') fail();
  } else if (type === 'server.terminal') {
    exact(payload, ['status', 'reason_code', 'retryable', 'final_sequence']);
    if (!['completed', 'failed', 'cancelled', 'closed'].includes(String(payload.status))) fail();
    boundedText(payload.reason_code, 100); sequence(payload.final_sequence);
    if (typeof payload.retryable !== 'boolean') fail();
  }
}

function validateFrame(value: unknown): PiClientFrame {
  const frame = object(value);
  exact(frame, ['schema_version', 'type', 'frame_id', 'generation', 'session_id', 'workspace_id', 'sent_at', 'payload']);
  if (frame.schema_version !== PI_CLIENT_PROTOCOL_VERSION || typeof frame.type !== 'string' || !FRAME_TYPES.has(frame.type as PiClientFrameType)) fail();
  id(frame.frame_id); id(frame.generation); id(frame.workspace_id); utcTimestamp(frame.sent_at);
  if (frame.session_id !== null) id(frame.session_id);
  safeJson(frame);
  validatePayload(frame.type as PiClientFrameType, frame.payload, frame.session_id as string | null);
  return frame as unknown as PiClientFrame;
}

function bytes(input: string | ArrayBuffer | Uint8Array): Uint8Array {
  if (typeof input === 'string') return new TextEncoder().encode(input);
  if (input instanceof Uint8Array) return input;
  return new Uint8Array(input);
}

export function decodePiClientFrame(input: string | ArrayBuffer | Uint8Array): PiClientFrame {
  const raw = bytes(input);
  if (raw.byteLength > MAX_PI_CLIENT_FRAME_BYTES) fail();
  let text: string;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(raw);
  } catch {
    fail();
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    fail();
  }
  return validateFrame(parsed);
}

export function encodePiClientFrame(frame: PiClientFrame): string {
  const validated = validateFrame(frame);
  const sortJson = (value: unknown): unknown => {
    if (Array.isArray(value)) return value.map(sortJson);
    if (value && typeof value === 'object') {
      return Object.fromEntries(
        Object.entries(value as Record<string, unknown>)
          .sort(([left], [right]) => left.localeCompare(right))
          .map(([key, nested]) => [key, sortJson(nested)]),
      );
    }
    return value;
  };
  const text = JSON.stringify(sortJson(validated));
  if (new TextEncoder().encode(text).byteLength > MAX_PI_CLIENT_FRAME_BYTES) fail();
  return text;
}
