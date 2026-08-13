import { describe, expect, it } from 'vitest';
import type {
  PiClientEvent,
  PiClientEventsPayload,
  PiClientFrame,
  PiClientReceiptPayload,
  PiClientSnapshotPayload,
  PiWorkbenchProjection,
} from '../agent/protocol/piClientProtocol';
import {
  initialPiWorkbenchRuntimeState,
  piWorkbenchRuntimeReducer,
  type PiClientBackpressurePayload,
  type PiClientTerminalPayload,
  type PiWorkbenchRuntimeAction,
  type PiWorkbenchRuntimeState,
} from '../agent/runtime/piWorkbenchRuntime';

const DIGEST_A = 'a'.repeat(64);
const DIGEST_B = 'b'.repeat(64);
const DIGEST_C = 'c'.repeat(64);
const DIGEST_D = 'd'.repeat(64);

function frame<TPayload extends Record<string, unknown>>(
  type: PiClientFrame<TPayload>['type'],
  payload: TPayload,
  generation = 'generation-1',
  sessionId: string | null = 'session-1',
  workspaceId = 'workspace-1',
): PiClientFrame<TPayload> {
  return {
    schema_version: 'agent.client.v2',
    type,
    frame_id: `${type}-${generation}`,
    generation,
    session_id: sessionId,
    workspace_id: workspaceId,
    sent_at: '2026-08-11T01:02:03Z',
    payload,
  };
}

function projection(
  cursor: number,
  status: PiWorkbenchProjection['status'] = 'running',
): PiWorkbenchProjection {
  return {
    schema_version: 'agent.pi.workbench.projection.v2', status, terminal: null,
    recovery: { availability: 'unavailable' },
    timeline: { availability: 'available', cursor, before_sequence: null, truncated: false, items: [] },
    pending_approval: null, queues: { steering: [], follow_up: [] },
    session_tree: { availability: 'unavailable' }, compaction: { availability: 'unavailable' },
    goal: { availability: 'unavailable' }, context: { availability: 'unavailable' },
    provenance: { availability: 'unavailable' },
  };
}

function snapshot(
  sequence: number,
  state: PiWorkbenchProjection = projection(sequence),
  stateDigest = DIGEST_A,
  generation = 'generation-1',
  sessionId: string | null = 'session-1',
  workspaceId = 'workspace-1',
): PiClientFrame<PiClientSnapshotPayload> {
  return frame(
    'server.snapshot',
    {
      sequence,
      projection_schema_version: 'agent.pi.workbench.projection.v2',
      state,
      state_digest: stateDigest,
    },
    generation,
    sessionId,
    workspaceId,
  );
}

function event(sequence: number): PiClientEvent {
  return {
    sequence,
    event_type: sequence === 1 ? 'turn.started' : 'turn.progress',
    message: `event-${sequence}`,
    payload: { sequence },
    payload_digest: DIGEST_B,
    projection_sequence: sequence,
  };
}

function events(
  fromSequence: number,
  toSequence = fromSequence,
  projectionDigest = DIGEST_C,
  generation = 'generation-1',
  sessionId: string | null = 'session-1',
  workspaceId = 'workspace-1',
): PiClientFrame<PiClientEventsPayload> {
  return frame(
    'server.events',
    {
      from_sequence: fromSequence,
      to_sequence: toSequence,
      projection_digest: projectionDigest,
      events: Array.from({ length: toSequence - fromSequence + 1 }, (_, offset) =>
        event(fromSequence + offset),
      ),
    },
    generation,
    sessionId,
    workspaceId,
  );
}

function receipt(
  commandId = 'command-1',
  idempotencyKey = 'idempotency-1',
  generation = 'generation-1',
  sessionId: string | null = 'session-1',
  workspaceId = 'workspace-1',
): PiClientFrame<PiClientReceiptPayload> {
  return frame(
    'server.receipt',
    {
      command_id: commandId,
      idempotency_key: idempotencyKey,
      kind: 'prompt',
      state: 'completed',
      duplicate: false,
      result: { status: 'running' },
    },
    generation,
    sessionId,
    workspaceId,
  );
}

function terminal(
  finalSequence: number,
  generation = 'generation-1',
  sessionId: string | null = 'session-1',
  workspaceId = 'workspace-1',
): PiClientFrame<PiClientTerminalPayload> {
  return frame(
    'server.terminal',
    {
      status: 'completed',
      reason_code: 'turn_completed',
      retryable: false,
      final_sequence: finalSequence,
    },
    generation,
    sessionId,
    workspaceId,
  );
}

function backpressure(
  retryable: boolean,
  generation = 'generation-1',
  sessionId: string | null = 'session-1',
): PiClientFrame<PiClientBackpressurePayload> {
  return frame(
    'server.backpressure',
    {
      code: 'queue_overflow',
      acknowledged_sequence: 0,
      max_unacknowledged: 64,
      retryable,
    },
    generation,
    sessionId,
  );
}

function reduce(state: PiWorkbenchRuntimeState, action: PiWorkbenchRuntimeAction) {
  return piWorkbenchRuntimeReducer(state, action);
}

function connected(
  state = initialPiWorkbenchRuntimeState,
  generation = 'generation-1',
): PiWorkbenchRuntimeState {
  return reduce(state, {
    type: 'socket_generation',
    generation,
    sessionId: 'session-1',
    workspaceId: 'workspace-1',
  }).state;
}

describe('Pi Workbench runtime state kernel', () => {
  it('rejects incremental events before an authoritative snapshot and makes ACK unsafe', () => {
    const result = reduce(connected(), { type: 'events_received', frame: events(0) });

    expect(result.outcome).toMatchObject({
      disposition: 'rejected',
      reason: 'snapshot_required',
      acknowledge: false,
      resync: 'initial',
      resyncRequest: { reason: 'initial', cursor: -1, projectionDigest: null },
    });
    expect(result.state.cursor).toBe(-1);
    expect(result.state.events).toEqual([]);
  });

  it('commits a snapshot, then applies one ordered batch and returns its ACK cursor', () => {
    const loaded = reduce(connected(), {
      type: 'snapshot_received',
      frame: snapshot(0, projection(0), DIGEST_A),
    });
    const applied = reduce(loaded.state, {
      type: 'events_received',
      frame: events(1, 2, DIGEST_C),
    });

    expect(loaded.outcome).toMatchObject({
      disposition: 'applied',
      acknowledge: true,
      ackThroughSequence: 0,
    });
    expect(applied.outcome).toMatchObject({
      disposition: 'applied',
      acknowledge: true,
      ackThroughSequence: 2,
    });
    expect(applied.state.snapshotApplied).toBe(true);
    expect(applied.state.cursor).toBe(2);
    expect(applied.state.projectionDigest).toBe(DIGEST_C);
    expect(applied.state.projection).toEqual(projection(0));
    expect(applied.state.events.map((item) => item.sequence)).toEqual([1, 2]);
  });

  it('restores the bounded authoritative timeline from a fresh snapshot', () => {
    const state = projection(3);
    state.timeline.items = [
      { sequence: 1, event_type: 'turn.started', message: 'started', payload: { turn_id: 'turn-1' }, payload_digest: DIGEST_A, projection_sequence: 1 },
      { sequence: 3, event_type: 'turn.progress', message: 'progress', payload: { diff: { relative_path: 'src/main.ts' } }, payload_digest: DIGEST_C, projection_sequence: 3 },
    ];
    const applied = reduce(connected(), {
      type: 'snapshot_received',
      frame: snapshot(3, state, DIGEST_D),
    });

    expect(applied.state.events).toEqual([
      { sequence: 1, event_type: 'turn.started', message: 'started', payload: { turn_id: 'turn-1' }, payload_digest: DIGEST_A, projection_sequence: 1 },
      { sequence: 3, event_type: 'turn.progress', message: 'progress', payload: { diff: { relative_path: 'src/main.ts' } }, payload_digest: DIGEST_C, projection_sequence: 3 },
    ]);
    expect(applied.state.cursor).toBe(3);
  });

  it('deduplicates an already committed batch but resyncs on a digest conflict without ACK', () => {
    const baseline = reduce(connected(), { type: 'snapshot_received', frame: snapshot(0) });
    const first = reduce(baseline.state, {
      type: 'events_received',
      frame: events(1, 1, DIGEST_C),
    });
    const duplicate = reduce(first.state, {
      type: 'events_received',
      frame: events(1, 1, DIGEST_C),
    });
    const conflicting = reduce(first.state, {
      type: 'events_received',
      frame: events(1, 1, DIGEST_D),
    });

    expect(duplicate.outcome).toMatchObject({
      disposition: 'duplicate',
      acknowledge: true,
      ackThroughSequence: 1,
    });
    expect(duplicate.state).toEqual(first.state);
    expect(conflicting.outcome).toMatchObject({
      disposition: 'rejected',
      reason: 'digest_mismatch',
      acknowledge: false,
      resync: 'digest_mismatch',
      resyncRequest: { reason: 'digest_mismatch', cursor: 1, projectionDigest: DIGEST_C },
    });
    expect(conflicting.state.cursor).toBe(1);
    expect(conflicting.state.phase).toBe('resyncing');
  });

  it('rejects a sequence gap, freezes incremental application, and resumes only after resync snapshot', () => {
    const baseline = reduce(connected(), { type: 'snapshot_received', frame: snapshot(0) });
    const gap = reduce(baseline.state, { type: 'events_received', frame: events(2) });
    const blocked = reduce(gap.state, { type: 'events_received', frame: events(1) });
    const resynced = reduce(gap.state, {
      type: 'snapshot_received',
      frame: snapshot(4, projection(4, 'waiting_approval'), DIGEST_D),
    });
    const resumed = reduce(resynced.state, {
      type: 'events_received',
      frame: events(5, 5, DIGEST_C),
    });

    expect(gap.outcome).toMatchObject({
      disposition: 'rejected',
      reason: 'sequence_gap',
      acknowledge: false,
      resync: 'gap',
      resyncRequest: { reason: 'gap', cursor: 0, projectionDigest: DIGEST_A },
    });
    expect(blocked.outcome).toMatchObject({ disposition: 'rejected', acknowledge: false });
    expect(blocked.state.cursor).toBe(0);
    expect(resynced.state).toMatchObject({
      phase: 'live',
      snapshotApplied: true,
      cursor: 4,
      projectionDigest: DIGEST_D,
      projection: { status: 'waiting_approval' },
      events: [],
      resync: null,
    });
    expect(resumed.state.cursor).toBe(5);
  });

  it('ignores stale socket generations and requires a fresh snapshot for the new generation', () => {
    const firstGeneration = reduce(connected(), { type: 'snapshot_received', frame: snapshot(0) });
    const secondGeneration = reduce(firstGeneration.state, {
      type: 'socket_generation',
      generation: 'generation-2',
      sessionId: 'session-1',
      workspaceId: 'workspace-1',
    });
    const stale = reduce(secondGeneration.state, {
      type: 'events_received',
      frame: events(1, 1, DIGEST_C, 'generation-1'),
    });
    const premature = reduce(secondGeneration.state, {
      type: 'events_received',
      frame: events(1, 1, DIGEST_C, 'generation-2'),
    });
    const current = reduce(secondGeneration.state, {
      type: 'snapshot_received',
      frame: snapshot(0, projection(0), DIGEST_D, 'generation-2'),
    });

    expect(stale.outcome).toMatchObject({
      disposition: 'ignored',
      reason: 'stale_generation',
      acknowledge: false,
    });
    expect(stale.state).toEqual(secondGeneration.state);
    expect(premature.outcome).toMatchObject({
      disposition: 'rejected',
      reason: 'snapshot_required',
      acknowledge: false,
    });
    expect(current.state.generation).toBe('generation-2');
    expect(current.state.projection).toEqual(projection(0));
  });

  it('fails closed on same-generation Session scope changes while allowing creation-intent binding', () => {
    const bound = reduce(connected(), {
      type: 'snapshot_received',
      frame: snapshot(0),
    });
    const mismatchedSnapshot = reduce(bound.state, {
      type: 'snapshot_received',
      frame: snapshot(1, projection(1), DIGEST_D, 'generation-1', 'session-2'),
    });
    const mismatchedGenerationScope = reduce(bound.state, {
      type: 'socket_generation',
      generation: 'generation-1',
      sessionId: 'session-2',
      workspaceId: 'workspace-1',
    });
    const creationIntent = reduce(initialPiWorkbenchRuntimeState, {
      type: 'socket_generation',
      generation: 'generation-create',
      sessionId: null,
      workspaceId: 'workspace-1',
    });
    const createdSession = reduce(creationIntent.state, {
      type: 'snapshot_received',
      frame: snapshot(0, projection(0), DIGEST_D, 'generation-create', 'session-created'),
    });

    expect(mismatchedSnapshot.outcome).toMatchObject({
      disposition: 'ignored',
      reason: 'scope_mismatch',
      acknowledge: false,
    });
    expect(mismatchedSnapshot.state).toEqual(bound.state);
    expect(mismatchedGenerationScope.outcome).toMatchObject({
      disposition: 'ignored',
      reason: 'scope_mismatch',
      acknowledge: false,
    });
    expect(mismatchedGenerationScope.state).toEqual(bound.state);
    expect(createdSession.outcome.disposition).toBe('applied');
    expect(createdSession.state.sessionId).toBe('session-created');
  });

  it('preserves receipts only across same-Session reconnects and clears all Session state on scope switch', () => {
    const received = reduce(
      reduce(connected(), { type: 'snapshot_received', frame: snapshot(0) }).state,
      { type: 'receipt_received', frame: receipt() },
    );
    const reconnected = reduce(received.state, {
      type: 'socket_generation',
      generation: 'generation-2',
      sessionId: 'session-1',
      workspaceId: 'workspace-1',
    });
    const duplicateAfterReconnect = reduce(reconnected.state, {
      type: 'receipt_received',
      frame: receipt('command-1', 'idempotency-1', 'generation-2'),
    });
    const switched = reduce(reconnected.state, {
      type: 'socket_generation',
      generation: 'generation-3',
      sessionId: 'session-2',
      workspaceId: 'workspace-2',
    });
    const acceptedInNewSession = reduce(switched.state, {
      type: 'receipt_received',
      frame: receipt('command-1', 'idempotency-1', 'generation-3', 'session-2', 'workspace-2'),
    });

    expect(reconnected.state.receipts).toHaveLength(1);
    expect(duplicateAfterReconnect.outcome.disposition).toBe('duplicate');
    expect(switched.state).toMatchObject({
      sessionId: 'session-2',
      workspaceId: 'workspace-2',
      phase: 'awaiting_snapshot',
      snapshotApplied: false,
      cursor: -1,
      projection: null,
      projectionDigest: null,
      events: [],
      receipts: [],
      terminal: null,
      eventDigests: {},
      batchDigests: {},
    });
    expect(acceptedInNewSession.outcome.disposition).toBe('applied');
    expect(acceptedInNewSession.state.receipts).toHaveLength(1);
  });

  it('accepts terminal only at the committed cursor and gives safe outcomes before, ahead of, or behind snapshot state', () => {
    const awaiting = reduce(connected(), {
      type: 'terminal_received',
      frame: terminal(0),
    });
    const baseline = reduce(connected(), { type: 'snapshot_received', frame: snapshot(0) });
    const ahead = reduce(baseline.state, {
      type: 'terminal_received',
      frame: terminal(2),
    });
    const blockedIncremental = reduce(ahead.state, {
      type: 'events_received',
      frame: events(1),
    });
    const cursorTwo = reduce(connected(), {
      type: 'snapshot_received',
      frame: snapshot(2, projection(2), DIGEST_D),
    });
    const behind = reduce(cursorTwo.state, {
      type: 'terminal_received',
      frame: terminal(1),
    });
    const exact = reduce(baseline.state, {
      type: 'terminal_received',
      frame: terminal(0),
    });

    expect(awaiting.outcome).toMatchObject({
      disposition: 'rejected',
      reason: 'snapshot_required',
      acknowledge: false,
      resync: 'initial',
    });
    expect(awaiting.state.terminal).toBeNull();
    expect(ahead.outcome).toMatchObject({
      disposition: 'rejected',
      reason: 'terminal_cursor_gap',
      acknowledge: false,
      resync: 'gap',
      resyncRequest: { cursor: 0, projectionDigest: DIGEST_A },
    });
    expect(ahead.state).toMatchObject({
      phase: 'resyncing',
      snapshotApplied: false,
      cursor: 0,
      terminal: null,
    });
    expect(blockedIncremental.outcome).toMatchObject({
      disposition: 'rejected',
      acknowledge: false,
    });
    expect(behind.outcome).toMatchObject({
      disposition: 'ignored',
      reason: 'terminal_cursor_stale',
      acknowledge: false,
    });
    expect(behind.state.phase).toBe('live');
    expect(behind.state.terminal).toBeNull();
    expect(exact.outcome).toMatchObject({ disposition: 'applied', acknowledge: false });
    expect(exact.state).toMatchObject({ phase: 'terminal', terminal: { final_sequence: 0 } });
  });

  it('deduplicates command receipts and rejects identity conflicts', () => {
    const baseline = connected();
    const first = reduce(baseline, { type: 'receipt_received', frame: receipt() });
    const duplicate = reduce(first.state, { type: 'receipt_received', frame: receipt() });
    const conflict = reduce(first.state, {
      type: 'receipt_received',
      frame: receipt('command-1', 'different-idempotency'),
    });

    expect(first.state.receipts).toHaveLength(1);
    expect(duplicate.outcome).toMatchObject({ disposition: 'duplicate', acknowledge: false });
    expect(duplicate.state).toEqual(first.state);
    expect(conflict.outcome).toMatchObject({
      disposition: 'rejected',
      reason: 'receipt_identity_conflict',
      acknowledge: false,
    });
  });

  it('does not bind a creation-intent session from a receipt before the first snapshot', () => {
    const creationIntent = reduce(initialPiWorkbenchRuntimeState, {
      type: 'socket_generation',
      generation: 'generation-create',
      sessionId: null,
      workspaceId: 'workspace-1',
    });
    const received = reduce(creationIntent.state, {
      type: 'receipt_received',
      frame: receipt('create-command', 'create-idempotency', 'generation-create', 'session-created'),
    });

    expect(received.outcome.disposition).toBe('applied');
    expect(received.state.sessionId).toBeNull();
    expect(received.state.snapshotApplied).toBe(false);
  });

  it('freezes on retryable backpressure and fails closed on non-retryable backpressure', () => {
    const live = reduce(connected(), { type: 'snapshot_received', frame: snapshot(0) });
    const recoverable = reduce(live.state, {
      type: 'backpressure_received',
      frame: backpressure(true),
    });
    const blocked = reduce(recoverable.state, {
      type: 'events_received',
      frame: events(1),
    });
    const resumed = reduce(recoverable.state, {
      type: 'snapshot_received',
      frame: snapshot(2, projection(2), DIGEST_D),
    });
    const failed = reduce(live.state, {
      type: 'backpressure_received',
      frame: backpressure(false),
    });
    const failedEvents = reduce(failed.state, {
      type: 'events_received',
      frame: events(1),
    });

    expect(recoverable.outcome).toMatchObject({
      disposition: 'applied',
      acknowledge: false,
      resync: 'queue_overflow',
      reason: 'backpressure',
    });
    expect(recoverable.state.phase).toBe('resyncing');
    expect(blocked.outcome).toMatchObject({ disposition: 'rejected', acknowledge: false });
    expect(resumed.state).toMatchObject({ phase: 'live', snapshotApplied: true, cursor: 2 });
    expect(failed.state.phase).toBe('failed');
    expect(failedEvents.outcome).toMatchObject({ disposition: 'rejected', acknowledge: false });
  });

  it('enters terminal state and rejects late incremental batches without regressing the cursor', () => {
    const baseline = reduce(connected(), { type: 'snapshot_received', frame: snapshot(0) });
    const terminal = reduce(baseline.state, {
      type: 'terminal_received',
      frame: frame('server.terminal', {
        status: 'completed',
        reason_code: 'turn_completed',
        retryable: false,
        final_sequence: 0,
      }),
    });
    const late = reduce(terminal.state, { type: 'events_received', frame: events(1) });
    const duplicateTerminal = reduce(terminal.state, {
      type: 'terminal_received',
      frame: frame('server.terminal', {
        status: 'completed',
        reason_code: 'turn_completed',
        retryable: false,
        final_sequence: 0,
      }),
    });

    expect(terminal.outcome).toMatchObject({ disposition: 'applied', acknowledge: false });
    expect(terminal.state.phase).toBe('terminal');
    expect(terminal.state.terminal).toMatchObject({ status: 'completed', final_sequence: 0 });
    expect(late.outcome).toMatchObject({
      disposition: 'rejected',
      reason: 'terminal_state',
      acknowledge: false,
    });
    expect(late.state.cursor).toBe(0);
    expect(duplicateTerminal.outcome).toMatchObject({
      disposition: 'duplicate',
      acknowledge: false,
    });
  });
});
