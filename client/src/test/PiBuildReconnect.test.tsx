import { act, renderHook } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type {
  AgentClientTicketGrant,
  AgentClientTicketRequest,
} from '../services/agentClientApi';
import type {
  PiClientCommandKind,
  PiClientEventsPayload,
  PiClientFrame,
  PiClientReceiptPayload,
  PiClientSnapshotPayload,
  PiWorkbenchProjection,
} from '../agent/protocol/piClientProtocol';
import {
  PiWorkbenchController,
  type PiWorkbenchTimerScheduler,
  type PiWorkbenchTransport,
  type PiWorkbenchTransportFactory,
} from '../agent/runtime/piWorkbenchController';
import { usePiWorkbench } from '../agent/runtime/usePiWorkbench';

const DIGEST_A = 'a'.repeat(64);
const DIGEST_B = 'b'.repeat(64);
const DIGEST_C = 'c'.repeat(64);

type ControllerHandlers = NonNullable<Parameters<PiWorkbenchTransportFactory>[0]['handlers']>;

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

function projection(cursor: number): PiWorkbenchProjection {
  return {
    schema_version: 'agent.pi.workbench.projection.v2', status: 'running', terminal: null,
    recovery: { availability: 'unavailable' },
    timeline: { availability: 'available', cursor, before_sequence: null, truncated: false, items: [] },
    pending_approval: null, queues: { steering: [], follow_up: [] },
    session_tree: { availability: 'unavailable' }, compaction: { availability: 'unavailable' },
    goal: { availability: 'unavailable' }, context: { availability: 'unavailable' },
    provenance: { availability: 'unavailable' },
  };
}

function snapshot(
  sequence = 0,
  generation = 'generation-1',
  sessionId: string | null = 'session-1',
): PiClientFrame<PiClientSnapshotPayload> {
  return frame(
    'server.snapshot',
    {
      sequence,
      projection_schema_version: 'agent.pi.workbench.projection.v2',
      state: projection(sequence),
      state_digest: DIGEST_A,
    },
    generation,
    sessionId,
  );
}

function eventBatch(
  fromSequence: number,
  projectionDigest = DIGEST_B,
  generation = 'generation-1',
  sessionId: string | null = 'session-1',
): PiClientFrame<PiClientEventsPayload> {
  return frame(
    'server.events',
    {
      from_sequence: fromSequence,
      to_sequence: fromSequence,
      projection_digest: projectionDigest,
      events: [{
        sequence: fromSequence,
        event_type: 'turn.progress',
        message: `event-${fromSequence}`,
        payload: { sequence: fromSequence },
        payload_digest: DIGEST_C,
        projection_sequence: fromSequence,
      }],
    },
    generation,
    sessionId,
  );
}

function receipt(
  commandId: string,
  idempotencyKey: string,
  generation = 'generation-1',
  sessionId: string | null = 'session-1',
  kind: PiClientCommandKind = 'prompt',
): PiClientFrame<PiClientReceiptPayload> {
  return frame(
    'server.receipt',
    {
      command_id: commandId,
      idempotency_key: idempotencyKey,
      kind,
      state: 'completed',
      duplicate: false,
      result: { accepted: true },
    },
    generation,
    sessionId,
  );
}

class ManualTimers implements PiWorkbenchTimerScheduler {
  private nextId = 1;
  private readonly callbacks = new Map<number, { callback: () => void; delay: number }>();
  private readonly clearedCallbacks: Array<() => void> = [];
  readonly delays: number[] = [];

  setTimeout(callback: () => void, delay: number): number {
    const id = this.nextId++;
    this.callbacks.set(id, { callback, delay });
    this.delays.push(delay);
    return id;
  }

  clearTimeout(handle: number): void {
    const entry = this.callbacks.get(handle);
    if (entry) this.clearedCallbacks.push(entry.callback);
    this.callbacks.delete(handle);
  }

  runNext(): void {
    const next = this.callbacks.entries().next().value as
      | [number, { callback: () => void; delay: number }]
      | undefined;
    if (!next) return;
    const [id, entry] = next;
    this.callbacks.delete(id);
    entry.callback();
  }

  runClearedCallbacks(): void {
    // A real timer cannot run after clearTimeout; this helper is only used to
    // prove the controller's lifecycle token also guards a stale callback.
    for (const callback of this.clearedCallbacks) callback();
  }

  get pending(): number {
    return this.callbacks.size;
  }
}

class FakeTransport implements PiWorkbenchTransport {
  readonly commands: Array<{
    kind: PiClientCommandKind;
    data: Record<string, unknown>;
    commandId: string;
    idempotencyKey: string;
  }> = [];
  readonly acknowledgements: Array<{ sequence: number; digest: string }> = [];
  readonly resyncs: Array<{ reason: string }> = [];
  connectCalls = 0;
  closeCalls = 0;
  ticketCalls = 0;
  closed = false;
  readonly handlers: ControllerHandlers;
  readonly ticket: AgentClientTicketRequest;
  readonly ticketIssuer: (request: AgentClientTicketRequest) => Promise<AgentClientTicketGrant>;

  constructor(
    handlers: ControllerHandlers,
    ticketIssuer: (request: AgentClientTicketRequest) => Promise<AgentClientTicketGrant>,
    ticket: AgentClientTicketRequest,
  ) {
    this.handlers = handlers;
    this.ticket = ticket;
    this.ticketIssuer = async (request) => {
      this.ticketCalls += 1;
      return ticketIssuer(request);
    };
  }

  async connect(): Promise<void> {
    this.connectCalls += 1;
    await this.ticketIssuer(this.ticket);
    if (this.closed) return;
    this.handlers.onConnectionChange?.('open', 0);
  }

  close(): void {
    this.closed = true;
    this.closeCalls += 1;
  }

  sendCommand(
    kind: PiClientCommandKind,
    data: Record<string, unknown>,
    identity: { commandId: string; idempotencyKey: string },
  ): { commandId: string; idempotencyKey: string } {
    this.commands.push({ kind, data: structuredClone(data), ...identity });
    return identity;
  }

  acknowledge(sequence: number, digest: string): void {
    this.acknowledgements.push({ sequence, digest });
  }

  requestResync(reason: string): void {
    this.resyncs.push({ reason });
  }

  emitSnapshot(value: PiClientFrame<PiClientSnapshotPayload>): void {
    this.handlers.onSnapshot(value);
  }

  emitEvents(value: PiClientFrame<PiClientEventsPayload>): void {
    this.handlers.onEvents(value);
  }

  emitReceipt(value: PiClientFrame<PiClientReceiptPayload>): void {
    this.handlers.onReceipt(value);
  }

  emitBackpressure(value: PiClientFrame): void {
    this.handlers.onBackpressure?.(value);
  }

  emitTerminal(value: PiClientFrame): void {
    this.handlers.onTerminal?.(value);
  }

  emitClose(attempt = 0): void {
    this.handlers.onConnectionChange?.('closed', attempt);
  }

  emitError(): void {
    this.handlers.onConnectionChange?.('error', 0);
  }
}

function grant(): AgentClientTicketGrant {
  return {
    schema_version: 'agent.client.v2',
    protocol: 'agent.client.v2',
    ticket: 'opaque-ticket-not-public-state',
    generation: 'generation-1',
    expires_at: '2026-08-11T01:03:03Z',
    websocket_path: '/agent-client/ws',
  };
}

function fixture(
  options: {
    timers?: ManualTimers;
    ticketIssuer?: (request: AgentClientTicketRequest) => Promise<AgentClientTicketGrant>;
    maxReconnectAttempts?: number;
  } = {},
) {
  const timers = options.timers ?? new ManualTimers();
  const transports: FakeTransport[] = [];
  const tickets: AgentClientTicketRequest[] = [];
  const factory: PiWorkbenchTransportFactory = (factoryOptions) => {
    tickets.push(factoryOptions.ticket);
    const transport = new FakeTransport(
      factoryOptions.handlers,
      options.ticketIssuer ?? (async () => grant()),
      factoryOptions.ticket,
    );
    transports.push(transport);
    return transport;
  };
  const controller = new PiWorkbenchController({
    transportFactory: factory,
    timers,
    idGenerator: (prefix) => `${prefix}-stable`,
    maxReconnectAttempts: options.maxReconnectAttempts ?? 4,
  });
  return { controller, timers, transports, tickets };
}

const scope = { workspaceId: 'workspace-1', sessionId: 'session-1' };

describe('Pi Workbench connection controller', () => {
  it('issues a ticket once for concurrent connect calls and creates one public socket', async () => {
    let releaseTicket!: (value: AgentClientTicketGrant) => void;
    const ticket = new Promise<AgentClientTicketGrant>((resolve) => { releaseTicket = resolve; });
    const { controller, transports } = fixture({ ticketIssuer: async () => ticket });

    const first = controller.connect(scope);
    const second = controller.connect(scope);
    releaseTicket(grant());
    await Promise.all([first, second]);

    expect(transports).toHaveLength(1);
    expect(transports[0]?.ticketCalls).toBe(1);
    controller.stop();
  });

  it('commits snapshots before batches and ACKs only after reducer commit', async () => {
    const { controller, transports } = fixture();
    await controller.connect(scope);
    const transport = transports[0]!;
    transport.emitEvents(eventBatch(0));
    expect(controller.getState().runtime.cursor).toBe(-1);
    expect(transport.acknowledgements).toEqual([]);
    expect(transport.resyncs).toEqual([{ reason: 'initial' }]);

    transport.emitSnapshot(snapshot(0));
    expect(transport.acknowledgements).toEqual([{ sequence: 0, digest: DIGEST_A }]);
    transport.emitEvents(eventBatch(1));
    expect(controller.getState().runtime.cursor).toBe(1);
    expect(transport.acknowledgements[transport.acknowledgements.length - 1]).toEqual({ sequence: 1, digest: DIGEST_B });
    controller.stop();
  });

  it('does not ACK rejected batches but safely ACKs an identical duplicate', async () => {
    const { controller, transports } = fixture();
    await controller.connect(scope);
    const transport = transports[0]!;
    transport.emitSnapshot(snapshot(0));
    transport.emitEvents(eventBatch(1, DIGEST_B));
    const ackCount = transport.acknowledgements.length;
    transport.emitEvents(eventBatch(1, DIGEST_B));
    expect(transport.acknowledgements).toHaveLength(ackCount + 1);
    transport.emitEvents(eventBatch(3, DIGEST_C));
    expect(transport.acknowledgements).toHaveLength(ackCount + 1);
    expect(transport.resyncs[transport.resyncs.length - 1]).toEqual({ reason: 'gap' });
    controller.stop();
  });

  it('resyncs on digest mismatch and invalid cursor, then resumes after snapshot replacement', async () => {
    const { controller, transports } = fixture();
    await controller.connect(scope);
    const transport = transports[0]!;
    transport.emitSnapshot(snapshot(0));
    transport.emitEvents(eventBatch(1, DIGEST_B));
    transport.emitEvents(eventBatch(1, DIGEST_C));
    expect(controller.getState().runtime.phase).toBe('resyncing');
    expect(transport.resyncs[transport.resyncs.length - 1]).toEqual({ reason: 'digest_mismatch' });
    transport.emitEvents(eventBatch(2, DIGEST_C));
    expect(controller.getState().runtime.cursor).toBe(1);
    transport.emitSnapshot(snapshot(4));
    transport.emitEvents(eventBatch(5));
    expect(controller.getState().runtime.cursor).toBe(5);
    controller.stop();
  });

  it('ignores stale generation frames and callbacks after a scope switch', async () => {
    const { controller, transports } = fixture();
    await controller.connect(scope);
    const oldTransport = transports[0]!;
    oldTransport.emitSnapshot(snapshot(0));
    await controller.setScope({ workspaceId: 'workspace-2', sessionId: 'session-2' });
    const currentTransport = transports[1]!;
    const before = controller.getState();
    oldTransport.emitEvents(eventBatch(1, DIGEST_B, 'generation-1'));
    oldTransport.emitClose();
    oldTransport.emitError();
    expect(controller.getState()).toEqual(before);
    currentTransport.emitSnapshot(snapshot(0, 'generation-2', 'session-2'));
    expect(controller.getState().runtime).toMatchObject({ generation: 'generation-2', sessionId: 'session-2' });
    controller.stop();
  });

  it('uses bounded exponential reconnect with one timer and stops stale callbacks', async () => {
    const timers = new ManualTimers();
    const { controller, transports } = fixture({ timers, maxReconnectAttempts: 3 });
    await controller.connect(scope);
    transports[0]!.emitClose();
    transports[0]!.emitClose();
    expect(timers.pending).toBe(1);
    expect(timers.delays).toEqual([250]);
    timers.runNext();
    await Promise.resolve();
    transports[1]!.emitClose();
    expect(timers.delays).toEqual([250, 500]);
    controller.stop();
    expect(timers.pending).toBe(0);
    timers.runClearedCallbacks();
    expect(transports).toHaveLength(2);
  });

  it('requests invalid-cursor resync without acknowledging the malformed batch', async () => {
    const { controller, transports } = fixture();
    await controller.connect(scope);
    const transport = transports[0]!;
    transport.emitSnapshot(snapshot(0));
    transport.emitEvents(eventBatch(-1));
    expect(transport.acknowledgements).toHaveLength(1);
    expect(transport.resyncs[transport.resyncs.length - 1]).toEqual({ reason: 'invalid_cursor' });
    expect(controller.getState().runtime.phase).toBe('resyncing');
    controller.stop();
  });

  it('surfaces retryable backpressure for resync and fails closed for non-retryable pressure', async () => {
    const { controller, transports } = fixture();
    await controller.connect(scope);
    const transport = transports[0]!;
    transport.emitSnapshot(snapshot(0));
    transport.emitBackpressure(frame('server.backpressure', {
      code: 'slow_consumer', acknowledged_sequence: 0, max_unacknowledged: 2, retryable: true,
    }));
    expect(controller.getState().connection.status).toBe('recoverable');
    expect(controller.getState().runtime.phase).toBe('resyncing');
    expect(transport.resyncs[transport.resyncs.length - 1]).toEqual({ reason: 'queue_overflow' });
    transport.emitSnapshot(snapshot(2));
    expect(controller.getState().runtime.phase).toBe('live');

    transport.emitBackpressure(frame('server.backpressure', {
      code: 'queue_overflow', acknowledged_sequence: 2, max_unacknowledged: 2, retryable: false,
    }));
    expect(controller.getState().connection.status).toBe('failed');
    expect(transport.closed).toBe(true);
    controller.stop();
  });

  it('replays an unreceipted command with stable identity and never duplicates the local receipt', async () => {
    const { controller, transports, timers } = fixture();
    await controller.connect(scope);
    const firstTransport = transports[0]!;
    firstTransport.emitSnapshot(snapshot(0));
    const identity = controller.sendCommand('prompt', { content: 'hello' }, { commandKey: 'turn-1' });
    firstTransport.emitClose();
    timers.runNext();
    await new Promise((resolve) => setTimeout(resolve, 0));
    const secondTransport = transports[1]!;
    expect(secondTransport.commands).toEqual([{
      kind: 'prompt', data: { content: 'hello' }, ...identity,
    }]);
    secondTransport.emitSnapshot(snapshot(0, 'generation-2'));
    secondTransport.emitReceipt(receipt(identity.commandId, identity.idempotencyKey, 'generation-2'));
    secondTransport.emitReceipt(receipt(identity.commandId, identity.idempotencyKey, 'generation-2'));
    expect(controller.getState().runtime.receipts).toHaveLength(1);
    expect(controller.sendCommand('prompt', { content: 'hello' }, { commandKey: 'turn-1' })).toEqual(identity);
    expect(() => controller.sendCommand('prompt', { content: 'changed' }, { commandKey: 'turn-1' })).toThrow();
    controller.stop();
  });

  it('closes terminal sessions, cleans timers, and never invokes SSE fallback', async () => {
    const timers = new ManualTimers();
    const { controller, transports } = fixture({ timers });
    await controller.connect(scope);
    const transport = transports[0]!;
    transport.emitSnapshot(snapshot(0));
    transport.emitTerminal(frame('server.terminal', {
      status: 'completed', reason_code: 'done', retryable: false, final_sequence: 0,
    }));
    expect(transport.closed).toBe(true);
    expect(timers.pending).toBe(0);
    expect(controller.getState().connection.status).toBe('closed');
    controller.stop();
  });

  it('stops the single connection on React unmount', async () => {
    const { controller, transports } = fixture();
    const rendered = renderHook(() => usePiWorkbench({ controller, scope }));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    expect(transports).toHaveLength(1);
    act(() => rendered.unmount());
    expect(transports[0]?.closed).toBe(true);
  });

  it('keeps ticket failures and secret-bearing errors out of public state', async () => {
    const secret = 'TOP-SECRET-TICKET';
    const { controller } = fixture({
      ticketIssuer: async () => { throw new Error(`ticket=${secret} runtime_token=private`); },
    });
    await controller.connect(scope);
    const publicState = JSON.stringify(controller.getState());
    expect(publicState).not.toContain(secret);
    expect(publicState).not.toContain('runtime_token');
    expect(controller.getState().connection.errorCode).toBe('ticket_unavailable');
    controller.stop();
  });

  it('classifies ticket failures from the default transport without exposing the underlying error', async () => {
    const secret = 'TOP-SECRET-DEFAULT-TICKET';
    let ticketCalls = 0;
    const controller = new PiWorkbenchController({
      maxReconnectAttempts: 0,
      ticketIssuer: async () => {
        ticketCalls += 1;
        throw new Error(`ticket=${secret} runtime_token=private`);
      },
      webSocketFactory: () => {
        throw new Error('socket must not be constructed after ticket failure');
      },
    });

    await controller.connect(scope);

    const publicState = JSON.stringify(controller.getState());
    expect(ticketCalls).toBe(1);
    expect(publicState).not.toContain(secret);
    expect(publicState).not.toContain('runtime_token');
    expect(controller.getState().connection.errorCode).toBe('ticket_unavailable');
    controller.stop();
  });

  it('fails closed on command identity drift without overwriting either alias', async () => {
    const { controller, transports } = fixture();
    await controller.connect(scope);
    const transport = transports[0]!;
    transport.emitSnapshot(snapshot(0));

    const first = controller.sendCommand('prompt', { content: 'first' }, {
      commandId: 'command-a',
      idempotencyKey: 'idempotency-a',
    });
    expect(() => controller.sendCommand('prompt', { content: 'first' }, {
      commandId: 'command-b',
      idempotencyKey: 'idempotency-a',
    })).toThrow();
    expect(() => controller.sendCommand('prompt', { content: 'first' }, {
      commandId: 'command-a',
      idempotencyKey: 'idempotency-b',
    })).toThrow();

    const keyed = controller.sendCommand('prompt', { content: 'keyed' }, {
      commandKey: 'logical-command',
      commandId: 'command-c',
      idempotencyKey: 'idempotency-c',
    });
    expect(() => controller.sendCommand('prompt', { content: 'keyed' }, {
      commandKey: 'logical-command',
      commandId: 'command-d',
      idempotencyKey: 'idempotency-c',
    })).toThrow();

    expect(controller.sendCommand('prompt', { content: 'first' }, {
      commandId: first.commandId,
      idempotencyKey: first.idempotencyKey,
    })).toEqual(first);
    expect(controller.sendCommand('prompt', { content: 'keyed' }, {
      commandId: keyed.commandId,
      idempotencyKey: keyed.idempotencyKey,
    })).toEqual(keyed);
    expect(new Set(transport.commands.map(({ commandId, idempotencyKey }) => `${commandId}:${idempotencyKey}`))).toHaveLength(2);
    controller.stop();
  });

  it('drops an unknown creation receipt before it enters public runtime state', async () => {
    const { controller, transports } = fixture();
    await controller.connect(scope);
    transports[0]!.emitReceipt(receipt(
      'unknown-command',
      'unknown-idempotency',
      'generation-1',
      'session-created',
      'session.create',
    ));

    expect(controller.getState().runtime.receipts).toHaveLength(0);
    expect(controller.getState().runtime.generation).toBeNull();
    controller.stop();
  });

  it('drops receipts whose command identity or kind drifts from the local command', async () => {
    const { controller, transports } = fixture();
    await controller.connect(scope);
    const transport = transports[0]!;
    transport.emitSnapshot(snapshot(0));
    const identity = controller.sendCommand('prompt', { content: 'known' }, {
      commandId: 'known-command',
      idempotencyKey: 'known-idempotency',
    });

    transport.emitReceipt(receipt(identity.commandId, 'drifted-idempotency'));
    transport.emitReceipt(receipt(identity.commandId, identity.idempotencyKey, 'generation-1', 'session-1', 'approval'));
    expect(controller.getState().runtime.receipts).toHaveLength(0);

    transport.emitReceipt(receipt(identity.commandId, identity.idempotencyKey));
    expect(controller.getState().runtime.receipts).toHaveLength(1);
    controller.stop();
  });
});

function createReceipt(
  commandId: string,
  idempotencyKey: string,
  result: Record<string, unknown> = { id: 'session-created' },
  duplicate = false,
): PiClientFrame<PiClientReceiptPayload> {
  return frame(
    'server.receipt',
    {
      command_id: commandId,
      idempotency_key: idempotencyKey,
      kind: 'session.create',
      state: 'completed',
      duplicate,
      result,
    },
    'generation-1',
    typeof result.id === 'string' ? result.id : typeof result.session_id === 'string' ? result.session_id : null,
  );
}

describe('Pi Workbench create-intent bind promotion', () => {
  const createScope = { workspaceId: 'workspace-1', sessionId: null };
  const createData = { agent_id: 'build', task_mode: 'build' };
  const createIdentity = {
    commandKey: 'pi-session-create',
    commandId: 'create-command',
    idempotencyKey: 'create-idempotency',
  };

  async function createdController() {
    const harness = fixture();
    await harness.controller.connect(createScope);
    const identity = harness.controller.sendCommand('session.create', createData, createIdentity);
    harness.transports[0]!.emitReceipt(createReceipt(identity.commandId, identity.idempotencyKey));
    return { ...harness, identity };
  }

  it('submits session.create only once for a stable caller-owned command key', async () => {
    const { controller, transports } = fixture();
    await controller.connect(createScope);
    const first = controller.sendCommand('session.create', createData, createIdentity);
    const second = controller.sendCommand('session.create', createData, createIdentity);
    expect(second).toEqual(first);
    expect(new Set(
      transports[0]!.commands
        .filter((command) => command.kind === 'session.create')
        .map((command) => command.commandId),
    ).size).toBe(1);
    controller.stop();
  });

  it('promotes create-intent scope to bind after a successful public create receipt', async () => {
    const { controller, tickets, identity } = await createdController();
    expect(tickets[0]).toEqual({ intent: 'create', workspace_id: 'workspace-1' });
    expect(controller.sendCommand('session.create', createData, createIdentity)).toEqual(identity);
    expect(tickets).toHaveLength(1);
    controller.stop();
  });

  it('reconnects with a bind ticket after create succeeds and does not create a second session', async () => {
    const { controller, transports, tickets, timers } = await createdController();
    transports[0]!.emitClose();
    timers.runNext();
    await Promise.resolve();

    expect(tickets).toEqual([
      { intent: 'create', workspace_id: 'workspace-1' },
      { intent: 'bind', workspace_id: 'workspace-1', session_id: 'session-created' },
    ]);
    expect(transports[1]!.commands.filter((command) => command.kind === 'session.create')).toHaveLength(0);
    expect(transports[0]!.commands.filter((command) => command.kind === 'session.create')).toHaveLength(1);
    controller.stop();
  });

  it('does not resubmit session.create after a duplicate or replayed create receipt', async () => {
    const { controller, transports, tickets, timers, identity } = await createdController();
    transports[0]!.emitReceipt(createReceipt(identity.commandId, identity.idempotencyKey, { id: 'session-created' }, true));
    controller.sendCommand('session.create', createData, createIdentity);
    transports[0]!.emitClose();
    timers.runNext();
    await Promise.resolve();

    expect(tickets[1]).toEqual({
      intent: 'bind',
      workspace_id: 'workspace-1',
      session_id: 'session-created',
    });
    expect(transports.flatMap((transport) => transport.commands).filter((command) => command.kind === 'session.create')).toHaveLength(1);
    controller.stop();
  });

  it('fails closed when a completed create receipt has no public session id', async () => {
    const { controller, transports, tickets, timers } = fixture();
    await controller.connect(createScope);
    const identity = controller.sendCommand('session.create', createData, createIdentity);
    transports[0]!.emitReceipt(createReceipt(identity.commandId, identity.idempotencyKey, { status: 'accepted' }));
    transports[0]!.emitClose();
    timers.runNext();
    await Promise.resolve();

    expect(tickets).toEqual([{ intent: 'create', workspace_id: 'workspace-1' }]);
    expect(controller.getState().connection).toMatchObject({ status: 'failed', errorCode: 'protocol_error' });
    expect(controller.getState().runtime.receipts).toHaveLength(0);
    controller.stop();
  });

  it('keeps generated identities opaque and distinct for the same text after a session switch', async () => {
    const { controller, transports } = fixture();
    await controller.connect(scope);
    transports[0]!.emitSnapshot(snapshot(0));
    const first = controller.sendCommand('prompt', { content: '同一段中文任务' });

    await controller.setScope({ workspaceId: 'workspace-1', sessionId: 'session-2' });
    transports[1]!.emitSnapshot(snapshot(0, 'generation-2', 'session-2'));
    const second = controller.sendCommand('prompt', { content: '同一段中文任务' });

    expect(second.commandId).not.toBe(first.commandId);
    expect(second.idempotencyKey).not.toBe(first.idempotencyKey);
    expect(first.commandId).toMatch(/^[A-Za-z0-9._:-]{1,200}$/);
    expect(second.idempotencyKey).toMatch(/^[A-Za-z0-9._:-]{1,200}$/);
    expect(first.commandId).not.toContain('同一段中文任务');
    expect(second.idempotencyKey).not.toContain('同一段中文任务');
    controller.stop();
  });

  it('fails closed when create receipt result id disagrees with the frame session id', async () => {
    const { controller, transports } = fixture();
    await controller.connect(createScope);
    const identity = controller.sendCommand('session.create', createData, createIdentity);
    transports[0]!.emitReceipt({
      ...createReceipt(identity.commandId, identity.idempotencyKey, { id: 'session-result' }),
      session_id: 'session-frame',
    });

    expect(controller.getState().connection).toMatchObject({
      status: 'failed',
      errorCode: 'protocol_error',
    });
    expect(controller.getState().runtime.receipts).toHaveLength(0);
    expect(transports[0]!.closed).toBe(true);
    controller.stop();
  });
});
