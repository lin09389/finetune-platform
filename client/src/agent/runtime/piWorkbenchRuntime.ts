import type {
  PiClientEvent,
  PiClientEventsPayload,
  PiClientFrame,
  PiClientReceiptPayload,
  PiClientSnapshotPayload,
} from '../protocol/piClientProtocol';

export type PiWorkbenchRuntimePhase =
  | 'awaiting_snapshot'
  | 'live'
  | 'resyncing'
  | 'terminal'
  | 'failed';

export type PiWorkbenchResyncReason =
  | 'initial'
  | 'gap'
  | 'invalid_cursor'
  | 'queue_overflow'
  | 'digest_mismatch';

export type PiWorkbenchRuntimeDisposition = 'applied' | 'duplicate' | 'ignored' | 'rejected';

export type PiWorkbenchRuntimeSource =
  | 'socket_generation'
  | 'snapshot'
  | 'events'
  | 'receipt'
  | 'terminal'
  | 'recovery';

export type PiWorkbenchRuntimeReason =
  | 'snapshot_required'
  | 'sequence_gap'
  | 'digest_mismatch'
  | 'invalid_batch'
  | 'terminal_state'
  | 'terminal_cursor_gap'
  | 'terminal_cursor_stale'
  | 'terminal_cursor_invalid'
  | 'receipt_identity_conflict'
  | 'terminal_conflict'
  | 'backpressure'
  | 'failed_state'
  | 'stale_generation'
  | 'scope_mismatch';

export interface PiWorkbenchResyncRequest {
  reason: PiWorkbenchResyncReason;
  cursor: number;
  projectionDigest: string | null;
}

export interface PiWorkbenchTerminalState extends Record<string, unknown> {
  status: 'completed' | 'failed' | 'cancelled' | 'closed';
  reason_code: string;
  retryable: boolean;
  final_sequence: number;
}

export interface PiClientBackpressurePayload extends Record<string, unknown> {
  code: 'slow_consumer' | 'queue_overflow';
  acknowledged_sequence: number;
  max_unacknowledged: number;
  retryable: boolean;
}

export interface PiWorkbenchFailureState extends Record<string, unknown> {
  code: 'non_retryable_backpressure';
  retryable: false;
}

export interface PiWorkbenchRuntimeState {
  generation: string | null;
  sessionId: string | null;
  workspaceId: string | null;
  phase: PiWorkbenchRuntimePhase;
  /** True only after a snapshot for the current socket generation is committed. */
  snapshotApplied: boolean;
  /** The last public outbox sequence committed into this projection. */
  cursor: number;
  projection: Record<string, unknown> | null;
  projectionDigest: string | null;
  events: PiClientEvent[];
  receipts: PiClientReceiptPayload[];
  terminal: PiWorkbenchTerminalState | null;
  backpressure: PiClientBackpressurePayload | null;
  failure: PiWorkbenchFailureState | null;
  resync: PiWorkbenchResyncRequest | null;
  /** Current-generation event/batch identities used for idempotent replay. */
  eventDigests: Record<string, string>;
  batchDigests: Record<string, string>;
}

export interface PiWorkbenchRuntimeOutcome {
  source: PiWorkbenchRuntimeSource;
  disposition: PiWorkbenchRuntimeDisposition;
  reason: PiWorkbenchRuntimeReason | null;
  /** 15B may send an ACK only when this is true. */
  acknowledge: boolean;
  ackThroughSequence: number | null;
  resync: PiWorkbenchResyncReason | null;
  /** Present on a rejected batch so 15B can request the exact safe resync. */
  resyncRequest: PiWorkbenchResyncRequest | null;
}

export interface PiWorkbenchRuntimeTransition {
  state: PiWorkbenchRuntimeState;
  outcome: PiWorkbenchRuntimeOutcome;
}

export type PiClientTerminalPayload = PiWorkbenchTerminalState;
export type PiClientTerminalFrame = PiClientFrame<PiClientTerminalPayload>;
export type PiClientBackpressureFrame = PiClientFrame<PiClientBackpressurePayload>;

export type PiWorkbenchRuntimeAction =
  | {
      type: 'socket_generation';
      generation: string;
      sessionId: string | null;
      workspaceId: string;
    }
  | {
      type: 'snapshot_received';
      frame: PiClientFrame<PiClientSnapshotPayload>;
    }
  | {
      type: 'events_received';
      frame: PiClientFrame<PiClientEventsPayload>;
    }
  | {
      type: 'receipt_received';
      frame: PiClientFrame<PiClientReceiptPayload>;
    }
  | {
      type: 'terminal_received';
      frame: PiClientTerminalFrame;
    }
  | {
      type: 'backpressure_received';
      frame: PiClientBackpressureFrame;
    }
  | {
      type: 'resync_requested';
      reason: PiWorkbenchResyncReason;
    };

export const initialPiWorkbenchRuntimeState: PiWorkbenchRuntimeState = {
  generation: null,
  sessionId: null,
  workspaceId: null,
  phase: 'awaiting_snapshot',
  snapshotApplied: false,
  cursor: -1,
  projection: null,
  projectionDigest: null,
  events: [],
  receipts: [],
  terminal: null,
  backpressure: null,
  failure: null,
  resync: null,
  eventDigests: {},
  batchDigests: {},
};

function clone<T>(value: T): T {
  return structuredClone(value);
}

function outcome(
  source: PiWorkbenchRuntimeSource,
  disposition: PiWorkbenchRuntimeDisposition,
  options: Partial<Omit<PiWorkbenchRuntimeOutcome, 'source' | 'disposition'>> = {},
): PiWorkbenchRuntimeOutcome {
  return {
    source,
    disposition,
    reason: options.reason ?? null,
    acknowledge: options.acknowledge ?? false,
    ackThroughSequence: options.ackThroughSequence ?? null,
    resync: options.resync ?? null,
    resyncRequest: options.resyncRequest ?? null,
  };
}

function transition(
  state: PiWorkbenchRuntimeState,
  source: PiWorkbenchRuntimeSource,
  disposition: PiWorkbenchRuntimeDisposition,
  options: Partial<Omit<PiWorkbenchRuntimeOutcome, 'source' | 'disposition'>> = {},
): PiWorkbenchRuntimeTransition {
  return {
    state,
    outcome: outcome(source, disposition, {
      ...options,
      resyncRequest: options.resync ? state.resync : null,
    }),
  };
}

function frameScope(
  state: PiWorkbenchRuntimeState,
  frame: PiClientFrame,
  source: PiWorkbenchRuntimeSource,
): PiWorkbenchRuntimeTransition | null {
  if (state.generation !== null && frame.generation !== state.generation) {
    return transition(state, source, 'ignored', { reason: 'stale_generation' });
  }
  if (state.workspaceId !== null && frame.workspace_id !== state.workspaceId) {
    return transition(state, source, 'ignored', { reason: 'scope_mismatch' });
  }
  if (state.sessionId !== null && frame.session_id !== state.sessionId) {
    return transition(state, source, 'ignored', { reason: 'scope_mismatch' });
  }
  return null;
}

function resyncState(
  state: PiWorkbenchRuntimeState,
  reason: PiWorkbenchResyncReason,
): PiWorkbenchRuntimeState {
  return {
    ...state,
    phase: reason === 'initial' ? 'awaiting_snapshot' : 'resyncing',
    snapshotApplied: false,
    resync: {
      reason,
      cursor: state.cursor,
      projectionDigest: state.projectionDigest,
    },
  };
}

function rejectBatch(
  state: PiWorkbenchRuntimeState,
  reason: PiWorkbenchRuntimeReason,
  resync: PiWorkbenchResyncReason | null,
): PiWorkbenchRuntimeTransition {
  const nextState = resync ? resyncState(state, resync) : state;
  return transition(nextState, 'events', 'rejected', { reason, resync });
}

function batchKey(payload: PiClientEventsPayload): string {
  return `${payload.from_sequence}:${payload.to_sequence}`;
}

function hasContiguousEvents(payload: PiClientEventsPayload): boolean {
  if (!Number.isSafeInteger(payload.from_sequence) || payload.from_sequence < 0) return false;
  if (!Number.isSafeInteger(payload.to_sequence) || payload.to_sequence < payload.from_sequence)
    return false;
  if (
    !Array.isArray(payload.events) ||
    payload.events.length !== payload.to_sequence - payload.from_sequence + 1
  )
    return false;
  return payload.events.every(
    (event, index) =>
      Number.isSafeInteger(event.sequence) && event.sequence === payload.from_sequence + index,
  );
}

function sameReceipt(left: PiClientReceiptPayload, right: PiClientReceiptPayload): boolean {
  return (
    left.command_id === right.command_id &&
    left.idempotency_key === right.idempotency_key &&
    left.kind === right.kind &&
    left.state === right.state &&
    left.error_code === right.error_code &&
    JSON.stringify(left.result) === JSON.stringify(right.result)
  );
}

function applySocketGeneration(
  state: PiWorkbenchRuntimeState,
  action: Extract<PiWorkbenchRuntimeAction, { type: 'socket_generation' }>,
): PiWorkbenchRuntimeTransition {
  if (state.generation === action.generation) {
    if (state.sessionId !== action.sessionId || state.workspaceId !== action.workspaceId) {
      return transition(state, 'socket_generation', 'ignored', { reason: 'scope_mismatch' });
    }
    return transition(state, 'socket_generation', 'duplicate');
  }
  const sameSessionScope =
    state.sessionId === action.sessionId && state.workspaceId === action.workspaceId;
  const nextState: PiWorkbenchRuntimeState = {
    ...state,
    generation: action.generation,
    sessionId: action.sessionId,
    workspaceId: action.workspaceId,
    phase: 'awaiting_snapshot',
    snapshotApplied: false,
    cursor: -1,
    projection: null,
    projectionDigest: null,
    events: [],
    receipts: sameSessionScope ? state.receipts : [],
    terminal: null,
    backpressure: null,
    failure: null,
    resync: {
      reason: 'initial',
      cursor: -1,
      projectionDigest: null,
    },
    eventDigests: {},
    batchDigests: {},
  };
  return transition(nextState, 'socket_generation', 'applied', { resync: 'initial' });
}

function applySnapshot(
  state: PiWorkbenchRuntimeState,
  frame: PiClientFrame<PiClientSnapshotPayload>,
): PiWorkbenchRuntimeTransition {
  const scoped = frameScope(state, frame, 'snapshot');
  if (scoped) return scoped;
  if (state.phase === 'failed') {
    return transition(state, 'snapshot', 'rejected', { reason: 'failed_state' });
  }
  const sequence = frame.payload.sequence;
  if (!Number.isSafeInteger(sequence) || sequence < -1) {
    const nextState = resyncState(state, 'invalid_cursor');
    return transition(nextState, 'snapshot', 'rejected', {
      reason: 'invalid_batch',
      resync: 'invalid_cursor',
    });
  }
  if (
    state.snapshotApplied &&
    state.cursor === sequence &&
    state.projectionDigest === frame.payload.state_digest &&
    JSON.stringify(state.projection) === JSON.stringify(frame.payload.state)
  ) {
    return transition(state, 'snapshot', 'duplicate', {
      acknowledge: sequence >= 0,
      ackThroughSequence: sequence >= 0 ? sequence : null,
    });
  }
  const nextState: PiWorkbenchRuntimeState = {
    ...state,
    generation: frame.generation,
    sessionId: frame.session_id,
    workspaceId: frame.workspace_id,
    phase: 'live',
    snapshotApplied: true,
    cursor: sequence,
    projection: clone(frame.payload.state),
    projectionDigest: frame.payload.state_digest,
    // Snapshot is authoritative: its bounded timeline replaces stale batches
    // during first load and resync, while later batches start after cursor.
    events: frame.payload.state.timeline.items.map((item) => ({
      sequence: item.sequence,
      event_type: item.event_type,
      message: item.message,
      payload: clone(item.payload),
      payload_digest: item.payload_digest,
      projection_sequence: item.projection_sequence,
    })),
    terminal: null,
    backpressure: null,
    failure: null,
    resync: null,
    eventDigests: Object.fromEntries(
      frame.payload.state.timeline.items.map((item) => [String(item.sequence), item.payload_digest]),
    ),
    batchDigests: {},
  };
  return transition(nextState, 'snapshot', 'applied', {
    acknowledge: sequence >= 0,
    ackThroughSequence: sequence >= 0 ? sequence : null,
  });
}

function applyEvents(
  state: PiWorkbenchRuntimeState,
  frame: PiClientFrame<PiClientEventsPayload>,
): PiWorkbenchRuntimeTransition {
  const scoped = frameScope(state, frame, 'events');
  if (scoped) return scoped;
  if (state.phase === 'failed') {
    return transition(state, 'events', 'rejected', { reason: 'failed_state' });
  }
  if (
    !state.snapshotApplied ||
    state.phase === 'awaiting_snapshot' ||
    state.phase === 'resyncing'
  ) {
    const reason = state.resync?.reason ?? 'initial';
    const nextState = state.resync ? state : resyncState(state, reason);
    return transition(nextState, 'events', 'rejected', {
      reason: 'snapshot_required',
      resync: reason,
    });
  }
  if (state.phase === 'terminal') {
    return transition(state, 'events', 'rejected', { reason: 'terminal_state' });
  }
  const payload = frame.payload;
  if (!hasContiguousEvents(payload) || !payload.projection_digest) {
    const nextState = resyncState(state, 'invalid_cursor');
    return transition(nextState, 'events', 'rejected', {
      reason: 'invalid_batch',
      resync: 'invalid_cursor',
    });
  }
  if (payload.from_sequence > state.cursor + 1) {
    return rejectBatch(state, 'sequence_gap', 'gap');
  }
  if (payload.from_sequence <= state.cursor) {
    if (payload.to_sequence > state.cursor) {
      return rejectBatch(state, 'sequence_gap', 'gap');
    }
    const key = batchKey(payload);
    const knownDigest = state.batchDigests[key];
    const knownEvents = payload.events.every(
      (event) => state.eventDigests[String(event.sequence)] === event.payload_digest,
    );
    if (knownDigest === payload.projection_digest && knownEvents) {
      return transition(state, 'events', 'duplicate', {
        acknowledge: true,
        ackThroughSequence: state.cursor,
      });
    }
    return rejectBatch(state, 'digest_mismatch', 'digest_mismatch');
  }
  if (payload.from_sequence !== state.cursor + 1) {
    return rejectBatch(state, 'sequence_gap', 'gap');
  }

  const eventDigests = { ...state.eventDigests };
  for (const event of payload.events) eventDigests[String(event.sequence)] = event.payload_digest;
  const nextState: PiWorkbenchRuntimeState = {
    ...state,
    phase: 'live',
    snapshotApplied: true,
    cursor: payload.to_sequence,
    projectionDigest: payload.projection_digest,
    events: [...state.events, ...clone(payload.events)],
    resync: null,
    eventDigests,
    batchDigests: {
      ...state.batchDigests,
      [batchKey(payload)]: payload.projection_digest,
    },
  };
  return transition(nextState, 'events', 'applied', {
    acknowledge: true,
    ackThroughSequence: payload.to_sequence,
  });
}

function applyReceipt(
  state: PiWorkbenchRuntimeState,
  frame: PiClientFrame<PiClientReceiptPayload>,
): PiWorkbenchRuntimeTransition {
  const scoped = frameScope(state, frame, 'receipt');
  if (scoped) return scoped;
  if (state.phase === 'failed') {
    return transition(state, 'receipt', 'rejected', { reason: 'failed_state' });
  }
  const receipt = frame.payload;
  const sameCommand = state.receipts.find((item) => item.command_id === receipt.command_id);
  const sameIdempotency = state.receipts.find(
    (item) => item.idempotency_key === receipt.idempotency_key,
  );
  if (sameCommand || sameIdempotency) {
    if (sameCommand && sameIdempotency && sameReceipt(sameCommand, receipt)) {
      return transition(state, 'receipt', 'duplicate');
    }
    return transition(state, 'receipt', 'rejected', { reason: 'receipt_identity_conflict' });
  }
  const nextState: PiWorkbenchRuntimeState = {
    ...state,
    generation: state.generation ?? frame.generation,
    // A creation-intent connection is allowed to bind its Session only from
    // the first authoritative snapshot. A receipt is not authoritative state.
    sessionId: state.sessionId,
    workspaceId: state.workspaceId ?? frame.workspace_id,
    receipts: [...state.receipts, clone(receipt)],
    backpressure: state.backpressure,
    failure: state.failure,
  };
  return transition(nextState, 'receipt', 'applied');
}

function applyBackpressure(
  state: PiWorkbenchRuntimeState,
  frame: PiClientBackpressureFrame,
): PiWorkbenchRuntimeTransition {
  const scoped = frameScope(state, frame, 'recovery');
  if (scoped) return scoped;
  const backpressure = clone(frame.payload);
  if (!backpressure.retryable) {
    const nextState: PiWorkbenchRuntimeState = {
      ...state,
      phase: 'failed',
      snapshotApplied: false,
      backpressure,
      failure: { code: 'non_retryable_backpressure', retryable: false },
      resync: null,
    };
    return transition(nextState, 'recovery', 'applied', { reason: 'backpressure' });
  }
  const nextState: PiWorkbenchRuntimeState = {
    ...resyncState(state, 'queue_overflow'),
    backpressure,
    failure: null,
  };
  return transition(nextState, 'recovery', 'applied', {
    reason: 'backpressure',
    resync: 'queue_overflow',
  });
}

function applyResyncRequest(
  state: PiWorkbenchRuntimeState,
  reason: PiWorkbenchResyncReason,
): PiWorkbenchRuntimeTransition {
  return transition(resyncState(state, reason), 'recovery', 'applied', { resync: reason });
}

function applyTerminal(
  state: PiWorkbenchRuntimeState,
  frame: PiClientTerminalFrame,
): PiWorkbenchRuntimeTransition {
  const scoped = frameScope(state, frame, 'terminal');
  if (scoped) return scoped;
  if (state.phase === 'failed') {
    return transition(state, 'terminal', 'rejected', { reason: 'failed_state' });
  }
  const terminal = frame.payload;
  if (
    !state.snapshotApplied ||
    state.phase === 'awaiting_snapshot' ||
    state.phase === 'resyncing'
  ) {
    const reason = state.resync?.reason ?? 'initial';
    const nextState = state.resync ? state : resyncState(state, reason);
    return transition(nextState, 'terminal', 'rejected', {
      reason: 'snapshot_required',
      resync: reason,
    });
  }
  if (state.terminal) {
    if (
      state.terminal.status === terminal.status &&
      state.terminal.reason_code === terminal.reason_code &&
      state.terminal.retryable === terminal.retryable &&
      state.terminal.final_sequence === terminal.final_sequence
    ) {
      return transition(state, 'terminal', 'duplicate');
    }
    return transition(state, 'terminal', 'rejected', { reason: 'terminal_conflict' });
  }
  if (!Number.isSafeInteger(terminal.final_sequence) || terminal.final_sequence < 0) {
    return transition(state, 'terminal', 'ignored', { reason: 'terminal_cursor_invalid' });
  }
  if (terminal.final_sequence > state.cursor) {
    const nextState = resyncState(state, 'gap');
    return transition(nextState, 'terminal', 'rejected', {
      reason: 'terminal_cursor_gap',
      resync: 'gap',
    });
  }
  if (terminal.final_sequence < state.cursor) {
    return transition(state, 'terminal', 'ignored', { reason: 'terminal_cursor_stale' });
  }
  const nextState: PiWorkbenchRuntimeState = {
    ...state,
    generation: state.generation ?? frame.generation,
    sessionId: state.sessionId ?? frame.session_id,
    workspaceId: state.workspaceId ?? frame.workspace_id,
    phase: 'terminal',
    terminal: clone(terminal),
    resync: null,
  };
  return transition(nextState, 'terminal', 'applied');
}

export function piWorkbenchRuntimeReducer(
  state: PiWorkbenchRuntimeState,
  action: PiWorkbenchRuntimeAction,
): PiWorkbenchRuntimeTransition {
  switch (action.type) {
    case 'socket_generation':
      return applySocketGeneration(state, action);
    case 'snapshot_received':
      return applySnapshot(state, action.frame);
    case 'events_received':
      return applyEvents(state, action.frame);
    case 'receipt_received':
      return applyReceipt(state, action.frame);
    case 'terminal_received':
      return applyTerminal(state, action.frame);
    case 'backpressure_received':
      return applyBackpressure(state, action.frame);
    case 'resync_requested':
      return applyResyncRequest(state, action.reason);
  }
}

export const piWorkbenchReducer = piWorkbenchRuntimeReducer;
export const reducePiWorkbenchRuntime = piWorkbenchRuntimeReducer;
export const initialPiWorkbenchState = initialPiWorkbenchRuntimeState;
