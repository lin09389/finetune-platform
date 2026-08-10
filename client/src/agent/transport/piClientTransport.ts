import {
  agentClientWebSocketUrl,
  issueAgentClientTicket,
  type AgentClientTicketGrant,
  type AgentClientTicketRequest,
} from '../../services/agentClientApi';
import {
  PI_CLIENT_PROTOCOL_VERSION,
  decodePiClientFrame,
  encodePiClientFrame,
  type PiClientCommandKind,
  type PiClientCommandPayload,
  type PiClientEventsPayload,
  type PiClientFrame,
  type PiClientReceiptPayload,
  type PiClientSnapshotPayload,
} from '../protocol/piClientProtocol';

export interface PiClientTransportHandlers {
  onConnectionChange?: (state: 'connecting' | 'open' | 'reconnecting' | 'closed' | 'error', attempt: number) => void;
  onSnapshot: (frame: PiClientFrame<PiClientSnapshotPayload>) => void | Promise<void>;
  onEvents: (frame: PiClientFrame<PiClientEventsPayload>) => void | Promise<void>;
  onReceipt: (frame: PiClientFrame<PiClientReceiptPayload>) => void | Promise<void>;
  onBackpressure?: (frame: PiClientFrame) => void;
  onTerminal?: (frame: PiClientFrame) => void;
  onProtocolError?: () => void;
}

export interface PiClientTransportOptions {
  ticket: AgentClientTicketRequest;
  clientId?: string;
  handlers: PiClientTransportHandlers;
  maxReconnectAttempts?: number;
  webSocketFactory?: (url: string, protocols: string[]) => WebSocket;
  ticketIssuer?: (request: AgentClientTicketRequest) => Promise<AgentClientTicketGrant>;
}

export interface PiClientCommandIdentity {
  commandId: string;
  idempotencyKey: string;
}

interface PendingCommand {
  kind: PiClientCommandKind;
  data: Record<string, unknown>;
  identity: PiClientCommandIdentity;
}

function newId(prefix: string): string {
  const uuid = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}-${uuid}`;
}

function frameBase(
  type: PiClientFrame['type'],
  generation: string,
  workspaceId: string,
  sessionId: string | null,
): Omit<PiClientFrame, 'payload'> {
  return {
    schema_version: PI_CLIENT_PROTOCOL_VERSION,
    type,
    frame_id: newId('client-frame'),
    generation,
    session_id: sessionId,
    workspace_id: workspaceId,
    sent_at: new Date().toISOString(),
  };
}

export class PiClientTransport {
  private readonly handlers: PiClientTransportHandlers;
  private readonly clientId: string;
  private readonly webSocketFactory: (url: string, protocols: string[]) => WebSocket;
  private readonly ticketIssuer: (request: AgentClientTicketRequest) => Promise<AgentClientTicketGrant>;
  private readonly maxReconnectAttempts: number;
  private ticketRequest: AgentClientTicketRequest;
  private socket: WebSocket | null = null;
  private generation: string | null = null;
  private sessionId: string | null;
  private expectedSequence: number | null = null;
  private projectionDigest: string | null = null;
  private reconnectAttempt = 0;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private heartbeatTimer: ReturnType<typeof setInterval> | null = null;
  private receiveChain: Promise<void> = Promise.resolve();
  private closed = false;
  private readyForCommands = false;
  private readonly pending = new Map<string, PendingCommand>();

  constructor(options: PiClientTransportOptions) {
    this.handlers = options.handlers;
    this.ticketRequest = { ...options.ticket };
    this.sessionId = options.ticket.session_id ?? null;
    this.clientId = options.clientId ?? newId('renderer');
    this.maxReconnectAttempts = options.maxReconnectAttempts ?? 8;
    this.webSocketFactory = options.webSocketFactory ?? ((url, protocols) => new WebSocket(url, protocols));
    this.ticketIssuer = options.ticketIssuer ?? issueAgentClientTicket;
  }

  async connect(): Promise<void> {
    if (this.closed || this.socket) return;
    const reconnecting = this.reconnectAttempt > 0;
    this.handlers.onConnectionChange?.(reconnecting ? 'reconnecting' : 'connecting', this.reconnectAttempt);
    let grant: AgentClientTicketGrant;
    try {
      grant = await this.ticketIssuer(this.ticketRequest);
    } catch {
      this.handlers.onConnectionChange?.('error', this.reconnectAttempt);
      this.scheduleReconnect();
      return;
    }
    if (grant.protocol !== PI_CLIENT_PROTOCOL_VERSION || grant.schema_version !== PI_CLIENT_PROTOCOL_VERSION) {
      this.handlers.onProtocolError?.();
      this.scheduleReconnect();
      return;
    }
    this.generation = grant.generation;
    this.readyForCommands = false;
    const socket = this.webSocketFactory(
      agentClientWebSocketUrl(grant.websocket_path),
      [PI_CLIENT_PROTOCOL_VERSION, `ticket.${grant.ticket}`],
    );
    this.socket = socket;
    socket.binaryType = 'arraybuffer';
    socket.onopen = () => {
      if (socket !== this.socket || this.closed || !this.generation) return;
      if (socket.protocol !== PI_CLIENT_PROTOCOL_VERSION) {
        this.handlers.onProtocolError?.();
        this.socket = null;
        socket.close(1002, 'agent client subprotocol mismatch');
        this.scheduleReconnect();
        return;
      }
      this.handlers.onConnectionChange?.('open', this.reconnectAttempt);
      this.sendFrame({
        ...frameBase('client.hello', this.generation, this.ticketRequest.workspace_id, this.sessionId),
        payload: {
          client_id: this.clientId,
          ...(this.expectedSequence === null ? {} : { last_sequence: Math.max(0, this.expectedSequence - 1) }),
          ...(this.projectionDigest ? { projection_digest: this.projectionDigest } : {}),
        },
      });
      this.startHeartbeat();
    };
    socket.onmessage = (event) => {
      this.receiveChain = this.receiveChain
        .then(() => this.receive(event.data))
        .catch(() => {
          this.handlers.onProtocolError?.();
          this.requestResync('invalid_cursor');
        });
    };
    socket.onerror = () => this.handlers.onConnectionChange?.('error', this.reconnectAttempt);
    socket.onclose = () => {
      if (socket !== this.socket) return;
      this.socket = null;
      this.readyForCommands = false;
      this.stopHeartbeat();
      if (!this.closed) this.scheduleReconnect();
    };
  }

  close(): void {
    this.closed = true;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    this.stopHeartbeat();
    this.socket?.close(1000, 'agent client transport closed');
    this.socket = null;
    this.handlers.onConnectionChange?.('closed', this.reconnectAttempt);
  }

  sendCommand(
    kind: PiClientCommandKind,
    data: Record<string, unknown>,
    identity?: Partial<PiClientCommandIdentity>,
  ): PiClientCommandIdentity {
    const stable: PiClientCommandIdentity = {
      commandId: identity?.commandId ?? newId('client-command'),
      idempotencyKey: identity?.idempotencyKey ?? newId('client-idempotency'),
    };
    this.pending.set(stable.commandId, { kind, data: structuredClone(data), identity: stable });
    if (this.readyForCommands) this.flushPending();
    return stable;
  }

  acknowledge(throughSequence: number, projectionDigest: string): void {
    if (!this.generation || !this.socket || this.socket.readyState !== WebSocket.OPEN) return;
    this.sendFrame({
      ...frameBase('client.ack', this.generation, this.ticketRequest.workspace_id, this.sessionId),
      payload: { through_sequence: throughSequence, projection_digest: projectionDigest },
    });
  }

  requestResync(reason: 'initial' | 'gap' | 'invalid_cursor' | 'queue_overflow' | 'digest_mismatch'): void {
    if (!this.generation || !this.socket || this.socket.readyState !== WebSocket.OPEN) return;
    this.readyForCommands = false;
    this.sendFrame({
      ...frameBase('client.resync', this.generation, this.ticketRequest.workspace_id, this.sessionId),
      payload: {
        reason,
        ...(this.expectedSequence === null ? {} : { cursor: Math.max(0, this.expectedSequence - 1) }),
        ...(this.projectionDigest ? { projection_digest: this.projectionDigest } : {}),
      },
    });
  }

  private async receive(data: unknown): Promise<void> {
    let input: string | ArrayBuffer | Uint8Array;
    if (typeof data === 'string' || data instanceof ArrayBuffer || data instanceof Uint8Array) input = data;
    else if (data instanceof Blob) input = await data.arrayBuffer();
    else {
      this.handlers.onProtocolError?.();
      this.requestResync('invalid_cursor');
      return;
    }
    let frame: PiClientFrame;
    try {
      frame = decodePiClientFrame(input);
    } catch {
      this.handlers.onProtocolError?.();
      this.requestResync('invalid_cursor');
      return;
    }
    if (frame.generation !== this.generation || frame.workspace_id !== this.ticketRequest.workspace_id) return;
    if (frame.type === 'server.snapshot') {
      const typed = frame as PiClientFrame<PiClientSnapshotPayload>;
      this.sessionId = typed.session_id;
      if (this.sessionId) {
        this.ticketRequest = { intent: 'bind', workspace_id: this.ticketRequest.workspace_id, session_id: this.sessionId };
      }
      this.expectedSequence = typed.payload.sequence + 1;
      this.projectionDigest = typed.payload.state_digest;
      await this.handlers.onSnapshot(typed);
      this.reconnectAttempt = 0;
      this.readyForCommands = true;
      this.flushPending();
      return;
    }
    if (frame.type === 'server.receipt') {
      const typed = frame as PiClientFrame<PiClientReceiptPayload>;
      const pending = this.pending.get(typed.payload.command_id);
      const creationReceipt = this.sessionId === null && pending?.kind === 'session.create' && typed.session_id !== null;
      if (!creationReceipt && frame.session_id !== this.sessionId) return;
      if (creationReceipt && typed.session_id) {
        this.sessionId = typed.session_id;
        this.ticketRequest = {
          intent: 'bind',
          workspace_id: this.ticketRequest.workspace_id,
          session_id: typed.session_id,
        };
      }
      this.pending.delete(typed.payload.command_id);
      await this.handlers.onReceipt(typed);
      return;
    }
    if (frame.session_id !== this.sessionId) return;
    if (frame.type === 'server.events') {
      const typed = frame as PiClientFrame<PiClientEventsPayload>;
      if (this.expectedSequence === null || typed.payload.from_sequence !== this.expectedSequence) {
        this.requestResync('gap');
        return;
      }
      await this.handlers.onEvents(typed);
      this.expectedSequence = typed.payload.to_sequence + 1;
      this.projectionDigest = typed.payload.projection_digest;
      return;
    }
    if (frame.type === 'server.backpressure') {
      this.readyForCommands = false;
      this.handlers.onBackpressure?.(frame);
      return;
    }
    if (frame.type === 'server.terminal') this.handlers.onTerminal?.(frame);
  }

  private flushPending(): void {
    if (!this.readyForCommands || !this.generation || !this.socket || this.socket.readyState !== WebSocket.OPEN) return;
    for (const command of this.pending.values()) {
      const payload: PiClientCommandPayload = {
        command_id: command.identity.commandId,
        idempotency_key: command.identity.idempotencyKey,
        kind: command.kind,
        data: command.data,
      };
      this.sendFrame({
        ...frameBase('client.command', this.generation, this.ticketRequest.workspace_id, this.sessionId),
        payload,
      });
    }
  }

  private sendFrame(frame: PiClientFrame): void {
    if (!this.socket || this.socket.readyState !== WebSocket.OPEN) return;
    this.socket.send(encodePiClientFrame(frame));
  }

  private startHeartbeat(): void {
    this.stopHeartbeat();
    this.heartbeatTimer = setInterval(() => {
      if (!this.generation || !this.socket || this.socket.readyState !== WebSocket.OPEN) return;
      this.sendFrame({
        ...frameBase('client.heartbeat', this.generation, this.ticketRequest.workspace_id, this.sessionId),
        payload: { heartbeat_id: newId('client-heartbeat') },
      });
    }, 15_000);
  }

  private stopHeartbeat(): void {
    if (this.heartbeatTimer) clearInterval(this.heartbeatTimer);
    this.heartbeatTimer = null;
  }

  private scheduleReconnect(): void {
    if (this.closed || this.reconnectTimer || this.reconnectAttempt >= this.maxReconnectAttempts) {
      if (!this.closed && this.reconnectAttempt >= this.maxReconnectAttempts) {
        this.handlers.onConnectionChange?.('closed', this.reconnectAttempt);
      }
      return;
    }
    const delay = Math.min(5_000, 250 * 2 ** this.reconnectAttempt);
    this.reconnectAttempt += 1;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      void this.connect();
    }, delay);
  }
}
