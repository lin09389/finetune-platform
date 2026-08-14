import {
  agentClientWebSocketUrl,
  issueAgentClientTicket,
  type AgentClientTicketGrant,
  type AgentClientTicketRequest,
} from '../../services/agentClientApi';
import {
  PiClientTransport,
  type PiClientCommandIdentity,
  type PiClientTransportHandlers,
} from '../transport/piClientTransport';
import type {
  PiClientCommandKind,
  PiClientEventsPayload,
  PiClientFrame,
  PiClientReceiptPayload,
  PiClientSnapshotPayload,
} from '../protocol/piClientProtocol';
import {
  initialPiWorkbenchRuntimeState,
  piWorkbenchRuntimeReducer,
  type PiClientBackpressureFrame,
  type PiClientTerminalFrame,
  type PiWorkbenchRuntimeAction,
  type PiWorkbenchRuntimeState,
  type PiWorkbenchRuntimeTransition,
  type PiWorkbenchResyncReason,
} from './piWorkbenchRuntime';

export interface PiWorkbenchScope {
  workspaceId: string;
  sessionId: string | null;
}

export type PiWorkbenchTimerHandle = number;

export interface PiWorkbenchTimerScheduler {
  setTimeout(callback: () => void, delay: number): PiWorkbenchTimerHandle;
  clearTimeout(handle: PiWorkbenchTimerHandle): void;
}

export interface PiWorkbenchTransport {
  /** Existing PiClientTransport already sends the invalid-frame resync itself. */
  protocolErrorResyncHandled?: boolean;
  /** A transport may classify a failure without exposing its underlying error. */
  connectionErrorCode?: 'ticket_unavailable' | 'transport_error' | null;
  connect(): Promise<void>;
  close(): void;
  sendCommand(
    kind: PiClientCommandKind,
    data: Record<string, unknown>,
    identity: PiClientCommandIdentity,
  ): PiClientCommandIdentity;
  acknowledge(throughSequence: number, projectionDigest: string): void;
  requestResync(reason: PiWorkbenchResyncReason): void;
}

export interface PiWorkbenchTransportFactoryOptions {
  ticket: AgentClientTicketRequest;
  clientId: string;
  ticketIssuer: (request: AgentClientTicketRequest) => Promise<AgentClientTicketGrant>;
  handlers: PiClientTransportHandlers;
  webSocketFactory?: (url: string, protocols: string[]) => WebSocket;
}

export type PiWorkbenchTransportFactory = (
  options: PiWorkbenchTransportFactoryOptions,
) => PiWorkbenchTransport;

export interface PiWorkbenchTimerOptions {
  timers?: PiWorkbenchTimerScheduler;
  baseReconnectDelayMs?: number;
  maxReconnectDelayMs?: number;
  maxReconnectAttempts?: number;
}

export interface PiWorkbenchControllerOptions extends PiWorkbenchTimerOptions {
  ticketIssuer?: (request: AgentClientTicketRequest) => Promise<AgentClientTicketGrant>;
  transportFactory?: PiWorkbenchTransportFactory;
  webSocketFactory?: (url: string, protocols: string[]) => WebSocket;
  clientId?: string;
  idGenerator?: (prefix: string) => string;
}

export type PiWorkbenchConnectionStatus =
  | 'idle'
  | 'connecting'
  | 'open'
  | 'reconnecting'
  | 'recoverable'
  | 'error'
  | 'failed'
  | 'closed';

export type PiWorkbenchConnectionErrorCode =
  | 'ticket_unavailable'
  | 'protocol_error'
  | 'transport_error'
  | 'non_retryable_backpressure'
  | null;

export interface PiWorkbenchConnectionState {
  status: PiWorkbenchConnectionStatus;
  attempt: number;
  generation: string | null;
  recovery: 'resyncing' | 'backpressure' | null;
  errorCode: PiWorkbenchConnectionErrorCode;
}

export interface PiWorkbenchControllerState {
  runtime: PiWorkbenchRuntimeState;
  connection: PiWorkbenchConnectionState;
}

export interface PiWorkbenchCommandOptions extends Partial<PiClientCommandIdentity> {
  /** Stable caller-owned key for retries after a lost receipt. */
  commandKey?: string;
}

interface CommandRecord {
  commandKey: string;
  kind: PiClientCommandKind;
  data: Record<string, unknown>;
  identity: PiClientCommandIdentity;
  receipt: PiClientReceiptPayload | null;
}

interface ActiveTransport {
  token: number;
  transport: PiWorkbenchTransport;
  frameSeen: boolean;
}

export type PiWorkbenchStateListener = (state: PiWorkbenchControllerState) => void;

const defaultTimers: PiWorkbenchTimerScheduler = {
  setTimeout: (callback, delay) => globalThis.setTimeout(callback, delay) as unknown as number,
  clearTimeout: (handle) => globalThis.clearTimeout(handle),
};

function defaultIdGenerator(prefix: string): string {
  const randomId = globalThis.crypto?.randomUUID?.();
  return `${prefix}-${randomId ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`}`;
}

function clone<T>(value: T): T {
  return structuredClone(value);
}

function stableJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(stableJson).join(',')}]`;
  if (value && typeof value === 'object') {
    return `{${Object.entries(value as Record<string, unknown>)
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([key, nested]) => `${JSON.stringify(key)}:${stableJson(nested)}`)
      .join(',')}}`;
  }
  return JSON.stringify(value) ?? 'undefined';
}

function sameScope(left: PiWorkbenchScope | null, right: PiWorkbenchScope): boolean {
  return left?.workspaceId === right.workspaceId && left.sessionId === right.sessionId;
}

function ticketRequest(scope: PiWorkbenchScope): AgentClientTicketRequest {
  if (scope.sessionId) {
    return { intent: 'bind', workspace_id: scope.workspaceId, session_id: scope.sessionId };
  }
  return { intent: 'create', workspace_id: scope.workspaceId };
}

const PUBLIC_SESSION_ID = /^[A-Za-z0-9._:-]{1,200}$/;

export function publicSessionIdFromCreateResult(result: Record<string, unknown>): string | null {
  const candidates = [result.id, result.session_id].filter((value) => value !== undefined && value !== null);
  if (candidates.length === 0 || candidates.some((value) => typeof value !== 'string' || !PUBLIC_SESSION_ID.test(value))) {
    return null;
  }
  const [first, ...rest] = candidates as string[];
  return first !== undefined && rest.every((value) => value === first) ? first : null;
}

function initialState(): PiWorkbenchControllerState {
  return {
    runtime: clone(initialPiWorkbenchRuntimeState),
    connection: {
      status: 'idle',
      attempt: 0,
      generation: null,
      recovery: null,
      errorCode: null,
    },
  };
}

function isRetryableResync(reason: PiWorkbenchResyncReason): boolean {
  return reason === 'initial' || reason === 'gap' || reason === 'invalid_cursor'
    || reason === 'queue_overflow' || reason === 'digest_mismatch';
}

class DefaultPiWorkbenchTransport implements PiWorkbenchTransport {
  private disposed = false;
  readonly protocolErrorResyncHandled = true;

  constructor(
    private readonly inner: PiClientTransport,
    private readonly getConnectionErrorCode: () => 'ticket_unavailable' | null,
  ) {}

  get connectionErrorCode(): 'ticket_unavailable' | null {
    return this.getConnectionErrorCode();
  }

  async connect(): Promise<void> {
    await this.inner.connect();
    if (this.disposed) this.inner.close();
  }

  close(): void {
    this.disposed = true;
    this.inner.close();
  }

  sendCommand(
    kind: PiClientCommandKind,
    data: Record<string, unknown>,
    identity: PiClientCommandIdentity,
  ): PiClientCommandIdentity {
    return this.inner.sendCommand(kind, data, identity);
  }

  acknowledge(throughSequence: number, projectionDigest: string): void {
    this.inner.acknowledge(throughSequence, projectionDigest);
  }

  requestResync(reason: PiWorkbenchResyncReason): void {
    this.inner.requestResync(reason);
  }
}

export const defaultPiWorkbenchTransportFactory: PiWorkbenchTransportFactory = (options) => {
  let ticketUnavailable = false;
  const transport = new PiClientTransport({
    ticket: options.ticket,
    clientId: options.clientId,
    handlers: options.handlers,
    ticketIssuer: async (request) => {
      try {
        return await options.ticketIssuer(request);
      } catch (error) {
        ticketUnavailable = true;
        throw error;
      }
    },
    maxReconnectAttempts: 0,
    ...(options.webSocketFactory ? { webSocketFactory: options.webSocketFactory } : {}),
  });
  return new DefaultPiWorkbenchTransport(
    transport,
    () => (ticketUnavailable ? 'ticket_unavailable' : null),
  );
};

export class PiWorkbenchController {
  private readonly ticketIssuer: (
    request: AgentClientTicketRequest,
  ) => Promise<AgentClientTicketGrant>;
  private readonly transportFactory: PiWorkbenchTransportFactory;
  private readonly timers: PiWorkbenchTimerScheduler;
  private readonly idGenerator: (prefix: string) => string;
  private readonly clientId: string;
  private readonly webSocketFactory?: (url: string, protocols: string[]) => WebSocket;
  private readonly baseReconnectDelayMs: number;
  private readonly maxReconnectDelayMs: number;
  private readonly maxReconnectAttempts: number;
  private readonly listeners = new Set<PiWorkbenchStateListener>();
  private readonly commands = new Map<string, CommandRecord>();
  private readonly commandIdToCommandKey = new Map<string, string>();
  private readonly idempotencyKeyToCommandKey = new Map<string, string>();
  private commandIdentitySequence = 0;
  private state: PiWorkbenchControllerState = initialState();
  private scope: PiWorkbenchScope | null = null;
  private activeTransport: ActiveTransport | null = null;
  private reconnectTimer: PiWorkbenchTimerHandle | null = null;
  private reconnectAttempt = 0;
  private scopeEpoch = 0;
  private transportToken = 0;
  private connectPromise: Promise<void> | null = null;
  private stopped = false;

  constructor(options: PiWorkbenchControllerOptions = {}) {
    this.ticketIssuer = options.ticketIssuer ?? issueAgentClientTicket;
    this.transportFactory = options.transportFactory ?? defaultPiWorkbenchTransportFactory;
    this.timers = options.timers ?? defaultTimers;
    this.idGenerator = options.idGenerator ?? defaultIdGenerator;
    this.clientId = options.clientId ?? this.idGenerator('renderer');
    this.webSocketFactory = options.webSocketFactory;
    this.baseReconnectDelayMs = Math.max(1, options.baseReconnectDelayMs ?? 250);
    this.maxReconnectDelayMs = Math.max(this.baseReconnectDelayMs, options.maxReconnectDelayMs ?? 5_000);
    this.maxReconnectAttempts = Math.max(0, options.maxReconnectAttempts ?? 8);
  }

  getState(): PiWorkbenchControllerState {
    return this.state;
  }

  subscribe(listener: PiWorkbenchStateListener): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  async connect(nextScope?: PiWorkbenchScope): Promise<void> {
    if (nextScope) {
      if (this.scope && !sameScope(this.scope, nextScope)) return this.setScope(nextScope);
      if (!this.scope) this.scope = { ...nextScope };
    }
    if (!this.scope || this.stopped) return;
    if (this.connectPromise) return this.connectPromise;
    if (this.activeTransport) return;
    const epoch = this.scopeEpoch;
    const reconnecting = this.reconnectAttempt > 0;
    const promise = this.openTransport(epoch, reconnecting);
    this.connectPromise = promise.finally(() => {
      if (this.scopeEpoch === epoch) this.connectPromise = null;
    });
    return this.connectPromise;
  }

  async setScope(nextScope: PiWorkbenchScope): Promise<void> {
    if (this.scope && sameScope(this.scope, nextScope) && !this.stopped) {
      return this.connect(nextScope);
    }
    this.invalidateConnection();
    this.scope = { ...nextScope };
    this.stopped = false;
    this.reconnectAttempt = 0;
    this.commands.clear();
    this.commandIdToCommandKey.clear();
    this.idempotencyKeyToCommandKey.clear();
    this.state = initialState();
    this.emit();
    return this.connect();
  }

  stop(): void {
    if (this.stopped && !this.activeTransport && this.reconnectTimer === null) return;
    this.stopped = true;
    this.scopeEpoch += 1;
    this.clearReconnectTimer();
    this.closeActiveTransport();
    this.connectPromise = null;
    this.state = {
      ...this.state,
      connection: {
        ...this.state.connection,
        status: 'closed',
        recovery: null,
      },
    };
    this.emit();
  }

  sendCommand(
    kind: PiClientCommandKind,
    data: Record<string, unknown>,
    options: PiWorkbenchCommandOptions = {},
  ): PiClientCommandIdentity {
    const commandKey = options.commandKey ?? options.commandId ?? options.idempotencyKey
      ?? this.idGenerator('command-key');
    const existingByCommandKey = this.commands.get(commandKey);
    const existingByIdentity = this.commandByIdentity(options.commandId, options.idempotencyKey);
    if (
      existingByCommandKey && existingByIdentity
      && existingByCommandKey.commandKey !== existingByIdentity.commandKey
    ) {
      throw new Error('command identity conflict');
    }
    const existing = existingByCommandKey ?? existingByIdentity;
    if (existing) {
      this.assertCommandMatches(existing, kind, data, options);
      return existing.identity;
    }
    const identity: PiClientCommandIdentity = {
      commandId: options.commandId ?? this.nextGeneratedIdentity('command'),
      idempotencyKey: options.idempotencyKey ?? this.nextGeneratedIdentity('idempotency'),
    };
    if (
      this.commandByCommandId(identity.commandId)
      || this.commandByIdempotencyKey(identity.idempotencyKey)
    ) {
      throw new Error('command identity conflict');
    }
    const record: CommandRecord = {
      commandKey,
      kind,
      data: clone(data),
      identity,
      receipt: null,
    };
    this.commands.set(commandKey, record);
    this.commandIdToCommandKey.set(identity.commandId, commandKey);
    this.idempotencyKeyToCommandKey.set(identity.idempotencyKey, commandKey);
    this.sendRecord(record);
    return identity;
  }

  prompt(content: string, commandKey?: string): PiClientCommandIdentity {
    return this.sendCommand('prompt', { content }, commandKey ? { commandKey } : {});
  }

  approval(partId: string, approved: boolean, commandKey?: string): PiClientCommandIdentity {
    return this.sendCommand('approval', { part_id: partId, approved }, commandKey ? { commandKey } : {});
  }

  steering(text: string, commandKey?: string): PiClientCommandIdentity {
    return this.sendCommand('steering', { text }, commandKey ? { commandKey } : {});
  }

  followUp(text: string, commandKey?: string): PiClientCommandIdentity {
    return this.sendCommand('follow_up', { text }, commandKey ? { commandKey } : {});
  }

  cancel(reason: 'user' = 'user', commandKey?: string): PiClientCommandIdentity {
    return this.sendCommand('cancel', { reason }, commandKey ? { commandKey } : {});
  }

  branch(targetId: string, options: { summarize?: boolean; customInstructions?: string; commandKey?: string } = {}): PiClientCommandIdentity {
    return this.sendCommand('branch', {
      target_id: targetId,
      ...(options.summarize === undefined ? {} : { summarize: options.summarize }),
      ...(options.customInstructions === undefined ? {} : { custom_instructions: options.customInstructions }),
    }, options.commandKey ? { commandKey: options.commandKey } : {});
  }

  compaction(customInstructions?: string, commandKey?: string): PiClientCommandIdentity {
    return this.sendCommand('compaction', customInstructions === undefined ? {} : {
      custom_instructions: customInstructions,
    }, commandKey ? { commandKey } : {});
  }

  diagnostics(reports: Array<Record<string, unknown>>, commandKey?: string): PiClientCommandIdentity {
    return this.sendCommand('diagnostics', { reports }, commandKey ? { commandKey } : {});
  }

  private async openTransport(epoch: number, reconnecting: boolean): Promise<void> {
    if (this.stopped || epoch !== this.scopeEpoch || !this.scope) return;
    const scope = this.scope;
    const token = ++this.transportToken;
    const handlers: PiClientTransportHandlers = {
      onConnectionChange: (status, attempt) => this.onConnectionChange(token, status, attempt),
      onSnapshot: (frame) => this.onSnapshot(token, frame),
      onEvents: (frame) => this.onEvents(token, frame),
      onReceipt: (frame) => this.onReceipt(token, frame),
      onBackpressure: (frame) => this.onBackpressure(token, frame as PiClientBackpressureFrame),
      onTerminal: (frame) => this.onTerminal(token, frame as PiClientTerminalFrame),
      onProtocolError: () => this.onProtocolError(token),
    };
    let transport: PiWorkbenchTransport;
    try {
      transport = this.transportFactory({
        ticket: ticketRequest(scope),
        clientId: this.clientId,
        ticketIssuer: this.ticketIssuer,
        handlers,
        ...(this.webSocketFactory ? { webSocketFactory: this.webSocketFactory } : {}),
      });
    } catch {
      this.onConnectFailure(epoch, token, 'transport_error');
      return;
    }
    this.activeTransport = { token, transport, frameSeen: false };
    this.setConnection({
      status: reconnecting ? 'reconnecting' : 'connecting',
      attempt: this.reconnectAttempt,
      errorCode: null,
    });
    try {
      await transport.connect();
      if (this.stopped || epoch !== this.scopeEpoch || this.activeTransport?.token !== token) {
        transport.close();
      }
    } catch {
      this.onConnectFailure(epoch, token, 'ticket_unavailable');
    }
  }

  private onConnectFailure(
    epoch: number,
    token: number,
    errorCode: Exclude<PiWorkbenchConnectionErrorCode, null>,
  ): void {
    if (this.stopped || epoch !== this.scopeEpoch) return;
    if (this.activeTransport?.token === token) this.closeActiveTransport();
    this.connectPromise = null;
    this.setConnection({ status: 'error', errorCode });
    this.scheduleReconnect(epoch);
  }

  private onConnectionChange(
    token: number,
    status: 'connecting' | 'open' | 'reconnecting' | 'closed' | 'error',
    attempt: number,
  ): void {
    if (!this.isCurrentTransport(token) || this.stopped) return;
    if (status === 'connecting' || status === 'reconnecting') {
      this.setConnection({ status, attempt, errorCode: null });
      return;
    }
    if (status === 'open') {
      this.setConnection({ status: 'open', attempt, errorCode: null });
      this.flushPending(token);
      return;
    }
    if (status === 'error') {
      this.setConnection({
        status: 'error',
        attempt,
        errorCode: this.activeTransport?.transport.connectionErrorCode ?? 'transport_error',
      });
      this.closeActiveTransport();
      this.connectPromise = null;
      this.scheduleReconnect(this.scopeEpoch);
      return;
    }
    this.setConnection({ status: 'closed', attempt });
    this.closeActiveTransport();
    this.connectPromise = null;
    this.scheduleReconnect(this.scopeEpoch);
  }

  private onSnapshot(token: number, frame: PiClientFrame<PiClientSnapshotPayload>): void {
    this.onFrame(token, { type: 'snapshot_received', frame });
  }

  private onEvents(token: number, frame: PiClientFrame<PiClientEventsPayload>): void {
    this.onFrame(token, { type: 'events_received', frame });
  }

  private onReceipt(token: number, frame: PiClientFrame<PiClientReceiptPayload>): void {
    const record = this.commandForReceipt(frame.payload);
    if (!record) return;
    if (record.kind === 'session.create' && frame.payload.state === 'completed') {
      const createdId = publicSessionIdFromCreateResult(frame.payload.result);
      if (
        !createdId
        || frame.session_id !== createdId
        || !this.scope
        || frame.workspace_id !== this.scope.workspaceId
        || (this.scope?.sessionId !== null && this.scope?.sessionId !== createdId)
      ) {
        this.failClosedProtocolIdentity();
        return;
      }
    }
    const transition = this.onFrame(token, { type: 'receipt_received', frame });
    if (!transition || (transition.outcome.disposition !== 'applied' && transition.outcome.disposition !== 'duplicate')) return;
    record.receipt = clone(frame.payload);
    this.bindCreatedSession(record, frame);
  }

  private bindCreatedSession(record: CommandRecord, frame: PiClientFrame<PiClientReceiptPayload>): void {
    const receipt = frame.payload;
    if (record.kind !== 'session.create' || receipt.state !== 'completed' || !this.scope) return;
    const createdId = publicSessionIdFromCreateResult(receipt.result);
    if (!createdId || frame.session_id !== createdId) {
      this.failClosedProtocolIdentity();
      return;
    }
    if (this.scope.sessionId && this.scope.sessionId !== createdId) {
      this.failClosedProtocolIdentity();
      return;
    }
    this.scope = { workspaceId: this.scope.workspaceId, sessionId: createdId };
  }

  private nextGeneratedIdentity(prefix: 'command' | 'idempotency'): string {
    this.commandIdentitySequence += 1;
    const seed = this.idGenerator(prefix).replace(/[^A-Za-z0-9._:-]/g, '-').slice(0, 96) || 'local';
    return `${prefix}-${this.scopeEpoch}-${this.commandIdentitySequence}-${seed}`.slice(0, 200);
  }

  private failClosedProtocolIdentity(): void {
    this.stopped = true;
    this.clearReconnectTimer();
    this.connectPromise = null;
    this.closeActiveTransport();
    this.setConnection({ status: 'failed', recovery: null, errorCode: 'protocol_error' });
  }

  private onBackpressure(token: number, frame: PiClientBackpressureFrame): void {
    if (!this.isCurrentTransport(token)) return;
    if (!this.ensureGeneration(token, frame)) return;
    this.dispatch(token, { type: 'backpressure_received', frame });
    if (frame.payload.retryable) {
      this.setConnection({ status: 'recoverable', recovery: 'backpressure', errorCode: null });
      return;
    }
    this.stopped = true;
    this.clearReconnectTimer();
    this.setConnection({ status: 'failed', recovery: null, errorCode: 'non_retryable_backpressure' });
    this.closeActiveTransport();
  }

  private onTerminal(token: number, frame: PiClientTerminalFrame): void {
    if (!this.isCurrentTransport(token)) return;
    if (!this.ensureGeneration(token, frame)) return;
    this.dispatch(token, { type: 'terminal_received', frame });
    if (this.state.runtime.phase !== 'terminal') return;
    this.stopped = true;
    this.clearReconnectTimer();
    this.closeActiveTransport();
    this.setConnection({ status: 'closed', recovery: null });
  }

  private onProtocolError(token: number): void {
    if (!this.isCurrentTransport(token)) return;
    this.dispatch(token, { type: 'resync_requested', reason: 'invalid_cursor' });
    this.setConnection({ status: 'recoverable', recovery: 'resyncing', errorCode: 'protocol_error' });
  }

  private onFrame(
    token: number,
    action: Extract<PiWorkbenchRuntimeAction, {
      type: 'snapshot_received' | 'events_received' | 'receipt_received';
    }>,
  ): PiWorkbenchRuntimeTransition | null {
    if (!this.isCurrentTransport(token) || this.stopped || !this.scope) return null;
    if (!this.ensureGeneration(token, action.frame)) return null;
    return this.dispatch(token, action);
  }

  private ensureGeneration(token: number, frame: PiClientFrame): boolean {
    const active = this.activeTransport;
    if (!active || active.token !== token || !this.scope) return false;
    if (!active.frameSeen) {
      active.frameSeen = true;
      this.dispatch(token, {
        type: 'socket_generation',
        generation: frame.generation,
        sessionId: this.scope.sessionId,
        workspaceId: this.scope.workspaceId,
      });
    }
    return true;
  }

  private dispatch(token: number, action: PiWorkbenchRuntimeAction): PiWorkbenchRuntimeTransition | null {
    if (!this.isCurrentTransport(token) && action.type !== 'socket_generation') return null;
    const transition = piWorkbenchRuntimeReducer(this.state.runtime, action);
    const snapshotCommitted = action.type === 'snapshot_received'
      && (transition.outcome.disposition === 'applied' || transition.outcome.disposition === 'duplicate')
      && transition.state.snapshotApplied;
    const recovery = snapshotCommitted
      ? null
      : transition.outcome.resync
        ? 'resyncing' as const
        : this.state.connection.recovery;
    if (snapshotCommitted) this.reconnectAttempt = 0;
    this.state = {
      runtime: transition.state,
      connection: {
        ...this.state.connection,
        generation: transition.state.generation,
        ...(snapshotCommitted ? { status: 'open', errorCode: null } : {}),
        recovery,
      },
    };
    this.emit();
    const active = this.activeTransport;
    if (transition.outcome.acknowledge && transition.outcome.ackThroughSequence !== null && active?.token === token) {
      const digest = transition.state.projectionDigest;
      if (digest) active.transport.acknowledge(transition.outcome.ackThroughSequence, digest);
    }
    if (
      action.type !== 'socket_generation' &&
      !(action.type === 'resync_requested' && active?.transport.protocolErrorResyncHandled) &&
      transition.outcome.resync &&
      active?.token === token &&
      isRetryableResync(transition.outcome.resync)
    ) {
      active.transport.requestResync(transition.outcome.resync);
    }
    return transition;
  }

  private sendRecord(record: CommandRecord): void {
    const active = this.activeTransport;
    if (!active || this.stopped) return;
    try {
      active.transport.sendCommand(record.kind, clone(record.data), record.identity);
    } catch {
      this.setConnection({ status: 'error', errorCode: 'transport_error' });
    }
  }

  private flushPending(token: number): void {
    if (!this.isCurrentTransport(token)) return;
    for (const record of this.commands.values()) {
      if (!record.receipt) this.sendRecord(record);
    }
  }

  private commandByIdentity(commandId?: string, idempotencyKey?: string): CommandRecord | undefined {
    const byCommandId = this.commandByCommandId(commandId);
    const byIdempotencyKey = this.commandByIdempotencyKey(idempotencyKey);
    if (
      byCommandId && byIdempotencyKey
      && byCommandId.commandKey !== byIdempotencyKey.commandKey
    ) {
      throw new Error('command identity conflict');
    }
    return byCommandId ?? byIdempotencyKey;
  }

  private commandByCommandId(commandId?: string): CommandRecord | undefined {
    if (commandId === undefined) return undefined;
    const commandKey = this.commandIdToCommandKey.get(commandId);
    return commandKey === undefined ? undefined : this.commands.get(commandKey);
  }

  private commandByIdempotencyKey(idempotencyKey?: string): CommandRecord | undefined {
    if (idempotencyKey === undefined) return undefined;
    const commandKey = this.idempotencyKeyToCommandKey.get(idempotencyKey);
    return commandKey === undefined ? undefined : this.commands.get(commandKey);
  }

  private assertCommandMatches(
    record: CommandRecord,
    kind: PiClientCommandKind,
    data: Record<string, unknown>,
    options: PiWorkbenchCommandOptions,
  ): void {
    if (
      record.kind !== kind
      || stableJson(record.data) !== stableJson(data)
      || (options.commandId !== undefined && options.commandId !== record.identity.commandId)
      || (
        options.idempotencyKey !== undefined
        && options.idempotencyKey !== record.identity.idempotencyKey
      )
    ) {
      throw new Error('command identity conflict');
    }
  }

  private commandForReceipt(receipt: PiClientReceiptPayload): CommandRecord | undefined {
    const byCommandId = this.commandByCommandId(receipt.command_id);
    const byIdempotencyKey = this.commandByIdempotencyKey(receipt.idempotency_key);
    if (
      !byCommandId
      || !byIdempotencyKey
      || byCommandId.commandKey !== byIdempotencyKey.commandKey
      || byCommandId.identity.commandId !== receipt.command_id
      || byIdempotencyKey.identity.idempotencyKey !== receipt.idempotency_key
      || byCommandId.kind !== receipt.kind
    ) {
      return undefined;
    }
    return byCommandId;
  }

  private scheduleReconnect(epoch: number): void {
    if (this.stopped || epoch !== this.scopeEpoch || this.reconnectTimer !== null) return;
    if (this.reconnectAttempt >= this.maxReconnectAttempts) {
      this.setConnection({
        status: 'closed',
        errorCode: this.state.connection.errorCode ?? 'transport_error',
      });
      return;
    }
    const delay = Math.min(
      this.maxReconnectDelayMs,
      this.baseReconnectDelayMs * 2 ** this.reconnectAttempt,
    );
    this.reconnectAttempt += 1;
    this.setConnection({ status: 'reconnecting', attempt: this.reconnectAttempt });
    this.reconnectTimer = this.timers.setTimeout(() => {
      if (this.stopped || epoch !== this.scopeEpoch) return;
      this.reconnectTimer = null;
      void this.connect();
    }, delay);
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) this.timers.clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
  }

  private invalidateConnection(): void {
    this.scopeEpoch += 1;
    this.clearReconnectTimer();
    this.closeActiveTransport();
    this.connectPromise = null;
  }

  private closeActiveTransport(): void {
    const active = this.activeTransport;
    this.activeTransport = null;
    active?.transport.close();
  }

  private isCurrentTransport(token: number): boolean {
    return this.activeTransport?.token === token;
  }

  private setConnection(update: Partial<PiWorkbenchConnectionState>): void {
    this.state = {
      ...this.state,
      connection: { ...this.state.connection, ...update },
    };
    this.emit();
  }

  private emit(): void {
    for (const listener of this.listeners) listener(this.state);
  }
}

export function createPiWorkbenchController(options: PiWorkbenchControllerOptions = {}): PiWorkbenchController {
  return new PiWorkbenchController(options);
}

export function agentClientTicketRequestForScope(scope: PiWorkbenchScope): AgentClientTicketRequest {
  return ticketRequest(scope);
}

export function agentClientWebSocketUrlForTicket(path = '/agent-client/ws'): string {
  return agentClientWebSocketUrl(path);
}
