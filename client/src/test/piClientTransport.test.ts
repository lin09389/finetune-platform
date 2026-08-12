import { describe, expect, it, vi } from 'vitest';
import { PiClientTransport } from '../agent/transport/piClientTransport';

class FakeSocket {
  static readonly OPEN = 1;
  binaryType = '';
  protocol = 'agent.client.v2';
  readyState = FakeSocket.OPEN;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;
  sent: string[] = [];
  send(value: string): void { this.sent.push(value); }
  close(): void { this.readyState = 3; }
}

function serverFrame(sequence: number): string {
  return JSON.stringify({
    schema_version: 'agent.client.v2', type: 'server.events', frame_id: `events-${sequence}`,
    generation: 'generation-1', session_id: 'session-1', workspace_id: 'workspace-1',
    sent_at: '2026-08-10T01:00:00Z',
    payload: {
      from_sequence: sequence, to_sequence: sequence, projection_digest: String(sequence).padStart(64, 'a'),
      events: [{
        sequence, event_type: 'turn.progress', message: `event-${sequence}`, payload: {},
        payload_digest: 'b'.repeat(64), projection_sequence: sequence,
      }],
    },
  });
}

function creationReceipt(commandId: string): string {
  return JSON.stringify({
    schema_version: 'agent.client.v2', type: 'server.receipt', frame_id: 'receipt-create',
    generation: 'generation-1', session_id: 'session-created', workspace_id: 'workspace-1',
    sent_at: '2026-08-10T01:00:00Z',
    payload: {
      command_id: commandId, idempotency_key: 'create-idempotency', kind: 'session.create',
      state: 'completed', duplicate: false, result: { id: 'session-created' },
    },
  });
}

function snapshotFrame(sequence: number): string {
  return JSON.stringify({
    schema_version: 'agent.client.v2', type: 'server.snapshot', frame_id: `snapshot-${sequence}`,
    generation: 'generation-1', session_id: 'session-1', workspace_id: 'workspace-1',
    sent_at: '2026-08-10T01:00:00Z',
    payload: {
      sequence,
      projection_schema_version: 'agent.pi.workbench.projection.v2',
      state: {
        schema_version: 'agent.pi.workbench.projection.v2', status: 'running', terminal: null,
        recovery: { availability: 'unavailable' },
        timeline: { availability: 'available', cursor: sequence, before_sequence: null, truncated: false, items: [] },
        pending_approval: null, queues: { steering: [], follow_up: [] },
        session_tree: { availability: 'unavailable' }, compaction: { availability: 'unavailable' },
        goal: { availability: 'unavailable' }, context: { availability: 'unavailable' },
        provenance: { availability: 'unavailable' },
      },
      state_digest: 'c'.repeat(64),
    },
  });
}

describe('PiClientTransport receive ordering', () => {
  it('serializes async inbound handlers and recovers from handler rejection', async () => {
    const socket = new FakeSocket();
    const order: string[] = [];
    let releaseFirst!: () => void;
    let markFirstStarted!: () => void;
    const firstBlocked = new Promise<void>((resolve) => { releaseFirst = resolve; });
    const firstStarted = new Promise<void>((resolve) => { markFirstStarted = resolve; });
    const onProtocolError = vi.fn();
    const transport = new PiClientTransport({
      ticket: { intent: 'bind', workspace_id: 'workspace-1', session_id: 'session-1' },
      ticketIssuer: async () => ({
        schema_version: 'agent.client.v2', protocol: 'agent.client.v2', ticket: 'opaque',
        generation: 'generation-1', expires_at: '2026-08-10T01:01:00Z', websocket_path: '/agent-client/ws',
      }),
      webSocketFactory: () => socket as unknown as WebSocket,
      handlers: {
        onSnapshot: () => undefined,
        onReceipt: () => undefined,
        onProtocolError,
        onEvents: async (frame) => {
          const sequence = frame.payload.from_sequence;
          order.push(`start-${sequence}`);
          if (sequence === 1) {
            markFirstStarted();
            await firstBlocked;
          }
          order.push(`end-${sequence}`);
          if (sequence === 2) throw new Error('consumer failed');
        },
      },
    });
    await transport.connect();
    socket.onopen?.();
    // The protocol is snapshot-first: without an authoritative baseline the
    // transport must resync instead of delivering incremental events.
    socket.onmessage?.({ data: snapshotFrame(0) });
    socket.onmessage?.({ data: serverFrame(1) });
    socket.onmessage?.({ data: serverFrame(2) });
    await firstStarted;
    expect(order).toEqual(['start-1']);
    releaseFirst();
    await new Promise((resolve) => setTimeout(resolve, 0));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(order).toEqual(['start-1', 'end-1', 'start-2', 'end-2']);
    expect(onProtocolError).toHaveBeenCalledTimes(1);
    expect(socket.sent.some((raw) => JSON.parse(raw).type === 'client.resync')).toBe(true);
    transport.close();
  });

  it('fails closed when the server does not select agent.client.v2', async () => {
    const socket = new FakeSocket();
    socket.protocol = 'ticket.not-a-protocol';
    const onProtocolError = vi.fn();
    const transport = new PiClientTransport({
      ticket: { intent: 'bind', workspace_id: 'workspace-1', session_id: 'session-1' },
      ticketIssuer: async () => ({
        schema_version: 'agent.client.v2', protocol: 'agent.client.v2', ticket: 'opaque',
        generation: 'generation-1', expires_at: '2026-08-10T01:01:00Z', websocket_path: '/agent-client/ws',
      }),
      webSocketFactory: () => socket as unknown as WebSocket,
      handlers: { onSnapshot: () => undefined, onEvents: () => undefined, onReceipt: () => undefined, onProtocolError },
      maxReconnectAttempts: 0,
    });
    await transport.connect();
    socket.onopen?.();
    expect(onProtocolError).toHaveBeenCalledTimes(1);
    expect(socket.sent).toEqual([]);
    transport.close();
  });

  it('binds to a created session as soon as its durable receipt arrives', async () => {
    const socket = new FakeSocket();
    const transport = new PiClientTransport({
      ticket: { intent: 'create', workspace_id: 'workspace-1' },
      ticketIssuer: async () => ({
        schema_version: 'agent.client.v2', protocol: 'agent.client.v2', ticket: 'opaque',
        generation: 'generation-1', expires_at: '2026-08-10T01:01:00Z', websocket_path: '/agent-client/ws',
      }),
      webSocketFactory: () => socket as unknown as WebSocket,
      handlers: { onSnapshot: () => undefined, onEvents: () => undefined, onReceipt: () => undefined },
    });
    await transport.connect();
    socket.onopen?.();
    const identity = transport.sendCommand(
      'session.create',
      { title: 'Build' },
      { commandId: 'create-command', idempotencyKey: 'create-idempotency' },
    );
    socket.onmessage?.({ data: creationReceipt(identity.commandId) });
    await new Promise((resolve) => setTimeout(resolve, 0));

    transport.requestResync('initial');
    const resync = socket.sent.map((raw) => JSON.parse(raw)).reverse().find((frame) => frame.type === 'client.resync');
    expect(resync?.session_id).toBe('session-created');
    transport.close();
  });
});
