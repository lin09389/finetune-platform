import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { AgentSession } from '../services/api';
import type { AgentRuntimePersistence } from '../agent/runtime/useAgentWorkbench';
import type {
  AgentClientTicketGrant,
  AgentClientTicketRequest,
} from '../services/agentClientApi';
import type {
  PiClientCommandKind,
  PiClientEventsPayload,
  PiClientFrame,
  PiClientCommandPayload,
  PiClientReceiptPayload,
  PiClientSnapshotPayload,
  PiWorkbenchProjection,
} from '../agent/protocol/piClientProtocol';
import { encodePiClientFrame } from '../agent/protocol/piClientProtocol';
import {
  PiWorkbenchController,
  type PiWorkbenchTimerScheduler,
  type PiWorkbenchTransport,
  type PiWorkbenchTransportFactory,
} from '../agent/runtime/piWorkbenchController';
import type { AgentTransport } from '../agent/transport/agentTransport';
import AgentWorkbenchRoute from '../agent/workbench/AgentWorkbenchRoute';
import PiAgentWorkbench from '../agent/workbench/PiAgentWorkbench';
import { timelineEntriesFromProjection } from '../agent/workbench/piWorkbenchViewModel';

const apiMocks = vi.hoisted(() => ({
  getAgentSession: vi.fn(),
  listWorkspaces: vi.fn(),
  validateWorkspacePath: vi.fn(),
}));

vi.mock('../services/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../services/api')>()),
  getAgentSession: apiMocks.getAgentSession,
  listWorkspaces: apiMocks.listWorkspaces,
  validateWorkspacePath: apiMocks.validateWorkspacePath,
}));

vi.mock('../services/agentClientApi', () => ({
  issueAgentClientTicket: vi.fn(async () => {
    throw new Error('ticket_unavailable');
  }),
  agentClientWebSocketUrl: () => 'ws://example.test/agent-client/ws',
}));

const DIGEST_A = 'a'.repeat(64);
const DIGEST_B = 'b'.repeat(64);
const DIGEST_C = 'c'.repeat(64);

type ControllerHandlers = NonNullable<Parameters<PiWorkbenchTransportFactory>[0]['handlers']>;

function sessionFacts(overrides: Partial<AgentSession> = {}): AgentSession {
  return {
    id: 'session-pi',
    agent_id: 'build',
    status: 'idle',
    title: 'Pi build',
    workspace_id: 'workspace-1',
    task_mode: 'build',
    metadata: { runtime_provider: 'pi' },
    parts: [],
    preferences: { pinned: false, archived: false },
    created_at: '2026-08-13T00:00:00Z',
    updated_at: '2026-08-13T00:00:00Z',
    ...overrides,
  };
}

function persistence(activeSessionId: string | null): AgentRuntimePersistence {
  return {
    read: () => ({ version: 1, activeSessionId, sessions: [] }),
    write: vi.fn(),
  };
}

function frame<TPayload extends Record<string, unknown>>(
  type: PiClientFrame<TPayload>['type'],
  payload: TPayload,
  generation = 'generation-1',
  sessionId: string | null = 'session-pi',
): PiClientFrame<TPayload> {
  return {
    schema_version: 'agent.client.v2',
    type,
    frame_id: `${type}-${generation}`,
    generation,
    session_id: sessionId,
    workspace_id: 'workspace-1',
    sent_at: '2026-08-13T01:02:03Z',
    payload,
  };
}

function projection(
  cursor: number,
  overrides: Partial<PiWorkbenchProjection> = {},
): PiWorkbenchProjection {
  return {
    schema_version: 'agent.pi.workbench.projection.v2',
    status: 'running',
    terminal: null,
    recovery: { availability: 'unavailable' },
    timeline: {
      availability: 'available',
      cursor,
      before_sequence: null,
      truncated: false,
      items: cursor < 0 ? [] : [{
        sequence: 0,
        event_type: 'prompt',
        message: '修复登录页',
        payload: { content: '修复登录页' },
        payload_digest: DIGEST_C,
        projection_sequence: 0,
      }],
    },
    pending_approval: null,
    queues: { steering: [], follow_up: [] },
    session_tree: { availability: 'unavailable' },
    compaction: { availability: 'unavailable' },
    goal: { availability: 'unavailable' },
    context: { availability: 'unavailable' },
    provenance: { availability: 'unavailable' },
    ...overrides,
  };
}

function snapshotFrame(
  sequence = 0,
  state: PiWorkbenchProjection = projection(sequence),
  generation = 'generation-1',
  sessionId: string | null = 'session-pi',
): PiClientFrame<PiClientSnapshotPayload> {
  return frame(
    'server.snapshot',
    {
      sequence,
      projection_schema_version: 'agent.pi.workbench.projection.v2',
      state,
      state_digest: DIGEST_A,
    },
    generation,
    sessionId,
  );
}

describe('Pi production projection event mapping', () => {
  it('maps production dotted event types to truthful Task 15C presentation states', () => {
    const entries = timelineEntriesFromProjection(projection(10, {
      ...projection(10),
      timeline: {
        availability: 'available',
        cursor: 10,
        before_sequence: null,
        truncated: false,
        items: [
          'turn.started',
          'turn.completed',
          'turn.failed',
          'runtime.cancellation.applied',
          'tool.started',
          'tool.completed',
          'tool.failed',
          'session.branch',
          'session.compaction',
          'permission_decided',
          'runtime.future_event',
        ].map((eventType, index) => ({
          sequence: index + 1,
          event_type: eventType,
          message: eventType,
          payload: {},
          payload_digest: DIGEST_C,
          projection_sequence: index + 1,
        })),
      },
    }));

    expect(entries.map(({ kind, status }) => [kind, status])).toEqual([
      ['turn_progress', 'running'],
      ['terminal', 'completed'],
      ['terminal', 'failed'],
      ['terminal', 'cancelled'],
      ['tool', 'running'],
      ['tool', 'completed'],
      ['tool', 'failed'],
      ['branch', 'unknown'],
      ['compaction', 'unknown'],
      ['approval', 'completed'],
      ['unknown', 'unknown'],
    ]);
  });
});

class ManualTimers implements PiWorkbenchTimerScheduler {
  private nextId = 1;
  private readonly callbacks = new Map<number, () => void>();
  delays: number[] = [];

  setTimeout(callback: () => void, delay: number): number {
    const id = this.nextId++;
    this.callbacks.set(id, callback);
    this.delays.push(delay);
    return id;
  }

  clearTimeout(handle: number): void {
    this.callbacks.delete(handle);
  }

  runNext(): void {
    const [id] = this.callbacks.keys();
    if (id === undefined) return;
    const callback = this.callbacks.get(id);
    this.callbacks.delete(id);
    callback?.();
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
  closed = false;
  readonly handlers: ControllerHandlers;
  readonly ticket: AgentClientTicketRequest;

  constructor(handlers: ControllerHandlers, ticket: AgentClientTicketRequest) {
    this.handlers = handlers;
    this.ticket = ticket;
  }

  async connect(): Promise<void> {
    if (this.closed) return;
    this.handlers.onConnectionChange?.('open', 0);
  }

  close(): void {
    this.closed = true;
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

  emitError(): void {
    this.handlers.onConnectionChange?.('error', 0);
  }

  emitTerminal(value: PiClientFrame): void {
    this.handlers.onTerminal?.(value);
  }
}

function grant(): AgentClientTicketGrant {
  return {
    schema_version: 'agent.client.v2',
    protocol: 'agent.client.v2',
    ticket: 'opaque-ticket-not-public-state',
    generation: 'generation-1',
    expires_at: '2026-08-13T01:03:03Z',
    websocket_path: '/agent-client/ws',
  };
}

function controllerFixture() {
  const timers = new ManualTimers();
  const transports: FakeTransport[] = [];
  const tickets: AgentClientTicketRequest[] = [];
  const factory: PiWorkbenchTransportFactory = (options) => {
    tickets.push(options.ticket);
    const transport = new FakeTransport(options.handlers, options.ticket);
    transports.push(transport);
    return transport;
  };
  const controller = new PiWorkbenchController({
    transportFactory: factory,
    timers,
    ticketIssuer: async () => grant(),
    idGenerator: (prefix) => `${prefix}-stable`,
    maxReconnectAttempts: 4,
  });
  return { controller, transports, tickets, timers };
}

function silentTransport(): AgentTransport {
  return {
    listAgents: vi.fn().mockResolvedValue([]),
    listSessions: vi.fn().mockResolvedValue([]),
    createSession: vi.fn(),
    getSession: vi.fn(),
    updateSessionPreferences: vi.fn(),
    getWorkspace: vi.fn(),
    prompt: vi.fn(),
    interrupt: vi.fn(),
    decidePermission: vi.fn(),
    approvePermission: vi.fn(),
    rejectPermission: vi.fn(),
    recoverNode: vi.fn(),
    startAsyncTask: vi.fn(),
    cancelAsyncTask: vi.fn(),
    reportDiagnostics: vi.fn().mockResolvedValue({ accepted: 0 }),
    connectStream: vi.fn().mockReturnValue({ close: vi.fn() }),
    connectGlobalStream: vi.fn().mockReturnValue({ close: vi.fn() }),
  } as AgentTransport;
}

function uniqueCommands(
  commands: Array<{ kind: PiClientCommandKind; commandId: string }>,
  kind?: PiClientCommandKind,
) {
  const selected = kind ? commands.filter((command) => command.kind === kind) : commands;
  return [...new Set(selected.map((command) => command.commandId))];
}

function renderRoute(activeSessionId: string | null) {
  return render(
    <AgentWorkbenchRoute
      persistence={persistence(activeSessionId)}
      transport={silentTransport()}
    />,
  );
}

describe('Pi Build route classification', () => {
  beforeEach(() => {
    apiMocks.getAgentSession.mockReset();
    apiMocks.listWorkspaces.mockReset();
    apiMocks.validateWorkspacePath.mockReset();
    apiMocks.listWorkspaces.mockResolvedValue([
      { id: 'workspace-1', name: 'Demo', local_path: 'C:/repo/demo', status: 'active' },
    ]);
    apiMocks.validateWorkspacePath.mockResolvedValue({
      ok: true,
      resolved_path: 'C:/repo/demo',
      allowed: true,
      exists: true,
      is_dir: true,
      needs_register: false,
      message: null,
      error_code: null,
    });
  });

  it('mounts Pi Workbench only when agent_id, task_mode, and runtime_provider all match', async () => {
    apiMocks.getAgentSession.mockResolvedValue(sessionFacts());
    renderRoute('session-pi');
    expect(await screen.findByTestId('pi-agent-workbench')).toBeInTheDocument();
    expect(screen.queryByTestId('legacy-agent-workbench')).not.toBeInTheDocument();
  });

  it('does not enter Pi when runtime_provider is missing', async () => {
    apiMocks.getAgentSession.mockResolvedValue(sessionFacts({ metadata: {} }));
    renderRoute('session-pi');
    expect(await screen.findByTestId('workbench-route-error')).toBeInTheDocument();
    expect(screen.queryByTestId('pi-agent-workbench')).not.toBeInTheDocument();
    expect(screen.queryByTestId('legacy-agent-workbench')).not.toBeInTheDocument();
  });

  it('does not enter Pi when agent_id or task_mode does not match', async () => {
    apiMocks.getAgentSession.mockResolvedValue(sessionFacts({
      agent_id: 'build',
      task_mode: 'train',
      metadata: { runtime_provider: 'pi' },
    }));
    renderRoute('session-train');
    expect(await screen.findByTestId('workbench-route-legacy-disabled')).toBeInTheDocument();
    expect(screen.queryByTestId('pi-agent-workbench')).not.toBeInTheDocument();
  });

  it('does not mount either event owner while the session query is loading', () => {
    apiMocks.getAgentSession.mockReturnValue(new Promise(() => undefined));
    renderRoute('session-pi');
    expect(screen.getByTestId('workbench-route-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('pi-agent-workbench')).not.toBeInTheDocument();
    expect(screen.queryByTestId('legacy-agent-workbench')).not.toBeInTheDocument();
  });

  it('fails closed on session lookup failure without legacy fallback', async () => {
    apiMocks.getAgentSession.mockRejectedValue(new Error('session lookup failed'));
    renderRoute('session-pi');
    expect(await screen.findByTestId('workbench-route-error')).toBeInTheDocument();
    expect(screen.queryByTestId('pi-agent-workbench')).not.toBeInTheDocument();
    expect(screen.queryByTestId('legacy-agent-workbench')).not.toBeInTheDocument();
  });

  it('fails closed for an explicit non-Pi session after the legacy route removal', async () => {
    apiMocks.getAgentSession.mockResolvedValue(sessionFacts({
      id: 'session-legacy',
      agent_id: 'build',
      task_mode: 'hybrid',
      metadata: { runtime_provider: 'deepagents' },
    }));
    renderRoute('session-legacy');
    expect(await screen.findByTestId('workbench-route-legacy-disabled')).toBeInTheDocument();
    expect(screen.queryByTestId('pi-agent-workbench')).not.toBeInTheDocument();
  });

  it('uses the Pi create path when there is no existing session', async () => {
    renderRoute(null);
    expect(screen.getByTestId('pi-agent-workbench')).toBeInTheDocument();
    expect(screen.queryByTestId('legacy-agent-workbench')).not.toBeInTheDocument();
    expect(apiMocks.getAgentSession).not.toHaveBeenCalled();
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
  });

  it('exposes an actionable Workspace choice for a clean user without a persisted path', async () => {
    localStorage.clear();
    apiMocks.validateWorkspacePath.mockResolvedValue({
      ok: false,
      resolved_path: null,
      allowed: false,
      exists: false,
      is_dir: false,
      needs_register: false,
      message: '未选择工作区',
      error_code: 'path_missing',
    });
    renderRoute(null);
    expect(await screen.findByRole('combobox', { name: '选择工作区' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '确认工作区' })).toBeDisabled();
  });

  it('persists the authoritative create receipt and refreshes into a bind scope', async () => {
    let persisted = { version: 1 as const, activeSessionId: null as string | null, sessions: [] as never[] };
    const persistence: AgentRuntimePersistence = {
      read: () => persisted,
      write: (value) => { persisted = value as typeof persisted; },
    };
    const firstHarness = controllerFixture();
    const first = render(
      <AgentWorkbenchRoute
        persistence={persistence}
        piController={firstHarness.controller}
      />,
    );
    await waitFor(() => expect(screen.getByRole('combobox', { name: '选择工作区' })).toBeInTheDocument());
    await userEvent.selectOptions(screen.getByRole('combobox', { name: '选择工作区' }), 'workspace-1');
    await userEvent.click(screen.getByRole('button', { name: '确认工作区' }));
    await waitFor(() => expect(screen.getByLabelText('提交任务')).toBeEnabled());
    await userEvent.type(screen.getByLabelText('提交任务'), '刷新后继续');
    await userEvent.click(screen.getByRole('button', { name: '提交任务' }));
    await waitFor(() => expect(firstHarness.transports[0]?.commands.some((command) => command.kind === 'session.create')).toBe(true));
    const createCommand = firstHarness.transports[0]!.commands.find((command) => command.kind === 'session.create')!;
    await act(async () => {
      firstHarness.transports[0]!.emitReceipt(frame('server.receipt', {
        command_id: createCommand.commandId,
        idempotency_key: createCommand.idempotencyKey,
        kind: 'session.create',
        state: 'completed',
        duplicate: false,
        result: { id: 'session-refreshed' },
      }, 'generation-1', 'session-refreshed'));
      firstHarness.transports[0]!.emitSnapshot(snapshotFrame(-1, projection(-1), 'generation-1', 'session-refreshed'));
    });
    await waitFor(() => expect(persisted.activeSessionId).toBe('session-refreshed'));
    expect(persisted.sessions[0]).toMatchObject({ id: 'session-refreshed', agentId: 'build', taskMode: 'build' });
    first.unmount();
    act(() => firstHarness.controller.stop());

    apiMocks.getAgentSession.mockResolvedValue(sessionFacts({ id: 'session-refreshed' }));
    const secondHarness = controllerFixture();
    render(<AgentWorkbenchRoute persistence={persistence} piController={secondHarness.controller} />);
    expect(await screen.findByTestId('pi-agent-workbench')).toBeInTheDocument();
    await waitFor(() => expect(secondHarness.tickets[0]).toEqual({
      intent: 'bind', workspace_id: 'workspace-1', session_id: 'session-refreshed',
    }));
    expect(secondHarness.tickets[0]).not.toEqual({ intent: 'create', workspace_id: 'workspace-1' });
    act(() => secondHarness.controller.stop());
  });
});

describe('Pi Workbench snapshot, isolation, and commands', () => {
  it('renders timeline entries from the authoritative snapshot in server order', async () => {
    const { controller, transports } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(1, {
        ...projection(1),
        timeline: {
          availability: 'available',
          cursor: 1,
          before_sequence: null,
          truncated: false,
          items: [
            {
              sequence: 0,
              event_type: 'prompt',
              message: '先改样式',
              payload: {},
              payload_digest: DIGEST_C,
              projection_sequence: 0,
            },
            {
              sequence: 1,
              event_type: 'tool',
              message: 'read_file',
              payload: {},
              payload_digest: DIGEST_B,
              projection_sequence: 1,
            },
          ],
        },
      }));
    });
    const items = screen.getAllByRole('listitem');
    expect(items.map((item) => item.getAttribute('data-entry-id'))).toEqual(['0', '1']);
    expect(screen.getByText('先改样式')).toBeInTheDocument();
    act(() => controller.stop());
  });

  it('ignores stale generation frames after a session switch', async () => {
    const { controller, transports } = controllerFixture();
    const view = render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(0));
    });
    await act(async () => {
      await controller.setScope({ workspaceId: 'workspace-1', sessionId: 'session-2' });
    });
    view.rerender(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-2"
        controller={controller}
      />,
    );
    const before = screen.queryByText('修复登录页');
    await act(async () => {
      transports[0]!.emitEvents(frame('server.events', {
        from_sequence: 1,
        to_sequence: 1,
        projection_digest: DIGEST_B,
        events: [{
          sequence: 1,
          event_type: 'prompt',
          message: 'stale generation must not render',
          payload: {},
          payload_digest: DIGEST_C,
          projection_sequence: 1,
        }],
      }));
    });
    expect(screen.queryByText('stale generation must not render')).not.toBeInTheDocument();
    expect(screen.queryByText('修复登录页')).toEqual(before);
    act(() => controller.stop());
  });

  it('enters resync recovery after a digest mismatch', async () => {
    const { controller, transports } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(0));
      transports[0]!.emitEvents(frame('server.events', {
        from_sequence: 0,
        to_sequence: 0,
        projection_digest: DIGEST_B,
        events: [{
          sequence: 0,
          event_type: 'turn.progress',
          message: 'progress',
          payload: {},
          payload_digest: DIGEST_C,
          projection_sequence: 0,
        }],
      }));
    });
    expect(await screen.findByText(/状态校验不一致/)).toBeInTheDocument();
    act(() => controller.stop());
  });

  it('disables mutating commands after a terminal snapshot', async () => {
    const { controller, transports } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(0, {
        ...projection(0),
        status: 'completed',
        terminal: { status: 'completed', reason_code: 'completed' },
      }));
      transports[0]!.emitTerminal(frame('server.terminal', {
        status: 'completed',
        reason_code: 'completed',
        retryable: false,
        final_sequence: 0,
      }));
    });
    expect(screen.getByRole('button', { name: /发\s*送/ })).toBeDisabled();
    expect(screen.getByRole('button', { name: /停止当前任务/ })).toBeDisabled();
    act(() => controller.stop());
  });

  it('shows a fail-closed error for an unknown projection version instead of inventing rows', async () => {
    const { controller, transports } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      transports[0]!.handlers.onSnapshot({
        ...snapshotFrame(0),
        payload: {
          sequence: 0,
          projection_schema_version: 'agent.pi.workbench.projection.v1' as never,
          state: {
            ...projection(0),
            schema_version: 'agent.pi.workbench.projection.v1' as never,
          },
          state_digest: DIGEST_A,
        },
      });
    });
    expect(await screen.findByText(/投影不可用|投影版本/)).toBeInTheDocument();
    expect(screen.queryByText('修复登录页')).not.toBeInTheDocument();
    act(() => controller.stop());
  });

  it('sends prompt, steering, follow-up, cancel, branch, and compaction through one controller', async () => {
    const { controller, transports } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(0, {
        ...projection(0),
        session_tree: { availability: 'available' },
        compaction: { availability: 'available' },
      }));
    });
    const prompt = screen.getByLabelText('提交任务');
    await userEvent.type(prompt, '继续实现');
    await userEvent.click(screen.getByRole('button', { name: '提交任务' }));
    await userEvent.type(screen.getByRole('textbox', { name: '插入引导或追问' }), '先跑测试');
    await userEvent.click(screen.getByRole('button', { name: /发\s*送/ }));
    await userEvent.click(screen.getByText('追加追问'));
    await userEvent.type(screen.getByRole('textbox', { name: '插入引导或追问' }), '补充边界');
    await userEvent.click(screen.getByRole('button', { name: /发\s*送/ }));
    await userEvent.click(screen.getByRole('button', { name: /停止当前任务/ }));
    await userEvent.click(screen.getByRole('button', { name: '压缩上下文' }));
    expect(uniqueCommands(transports[0]!.commands).map((commandId) => (
      transports[0]!.commands.find((command) => command.commandId === commandId)?.kind
    ))).toEqual([
      'prompt',
      'steering',
      'follow_up',
      'cancel',
      'compaction',
    ]);
    act(() => controller.stop());
  }, 15_000);

  it('approves with the session-bound part_id from the projection, not the row id', async () => {
    const { controller, transports } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(2, {
        ...projection(2),
        status: 'waiting_approval',
        timeline: {
          availability: 'available',
          cursor: 2,
          before_sequence: null,
          truncated: false,
          items: [{
            sequence: 1,
            event_type: 'permission_asked',
            message: '历史审批已经处理',
            payload: {
              pending_approval: {
                part_id: 'part-old-1',
                allowed_decisions: ['approve', 'reject'],
                tool: { name: 'edit', summary: '历史审批已经处理' },
              },
            },
            payload_digest: DIGEST_B,
            projection_sequence: 1,
          }, {
            sequence: 2,
            event_type: 'permission_asked',
            message: '写入 src/login.tsx 前需要确认',
            payload: {
              pending_approval: {
                part_id: 'part-real-7',
                allowed_decisions: ['approve', 'reject'],
                tool: { name: 'edit', summary: '写入 src/login.tsx 前需要确认' },
              },
            },
            payload_digest: DIGEST_C,
            projection_sequence: 2,
          }],
        },
        pending_approval: {
          part_id: 'part-real-7',
          allowed_decisions: ['approve', 'reject'],
          tool: { name: 'edit', summary: '写入 src/login.tsx 前需要确认' },
        },
      }));
    });
    expect(screen.getAllByRole('button', { name: /批\s*准/ })).toHaveLength(1);
    await userEvent.click(screen.getByRole('button', { name: /批\s*准/ }));
    expect(transports[0]!.commands).toEqual([
      expect.objectContaining({
        kind: 'approval',
        data: { part_id: 'part-real-7', approved: true },
      }),
    ]);
    act(() => controller.stop());
  });

  it('recovers an approval action when the authoritative pending row was truncated from the timeline', async () => {
    const { controller, transports } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(2, {
        ...projection(2),
        status: 'waiting_approval',
        timeline: {
          availability: 'available',
          cursor: 2,
          before_sequence: 0,
          truncated: true,
          items: [{
            sequence: 2,
            event_type: 'turn_progress',
            message: '恢复后的进度',
            payload: { phase: 'waiting_approval' },
            payload_digest: DIGEST_C,
            projection_sequence: 2,
          }],
        },
        pending_approval: {
          part_id: 'part-recovered-9',
          allowed_decisions: ['approve', 'reject'],
          tool: { name: 'edit', summary: '恢复后仍需确认的修改' },
        },
      }));
    });
    expect(screen.getAllByRole('button', { name: /批\s*准/ })).toHaveLength(1);
    await userEvent.click(screen.getByRole('button', { name: /批\s*准/ }));
    expect(transports[0]!.commands).toEqual([
      expect.objectContaining({
        kind: 'approval',
        data: { part_id: 'part-recovered-9', approved: true },
      }),
    ]);
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(3, {
        ...projection(3),
        pending_approval: null,
      }));
    });
    expect(screen.queryByRole('button', { name: /批\s*准/ })).not.toBeInTheDocument();
    act(() => controller.stop());
  });

  it('renders manual-review terminal state as failed instead of cancelled', async () => {
    const { controller, transports } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(3, {
        ...projection(3),
        status: 'completed',
        terminal: { status: 'needs_manual_review', reason_code: 'operator_review' },
      }));
    });
    expect(screen.getByText(/会话执行失败/)).toBeInTheDocument();
    expect(screen.queryByText('会话已取消')).not.toBeInTheDocument();
    act(() => controller.stop());
  });

  it('does not resubmit a prompt when the same command is clicked twice', async () => {
    const { controller, transports } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(0));
    });
    const prompt = screen.getByLabelText('提交任务');
    await userEvent.type(prompt, '只发送一次');
    await userEvent.click(screen.getByRole('button', { name: '提交任务' }));
    await userEvent.click(screen.getByRole('button', { name: '提交任务' }));
    expect(uniqueCommands(transports[0]!.commands, 'prompt')).toHaveLength(1);
    act(() => controller.stop());
  });

  it('uses bounded opaque wire identities, suppresses only in-flight duplicates, and permits the same text after receipt', async () => {
    const { controller, transports } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(0));
    });
    const prompt = screen.getByLabelText('提交任务');
    await userEvent.type(prompt, '继续实现登录页');
    await userEvent.click(screen.getByRole('button', { name: '提交任务' }));
    await userEvent.click(screen.getByRole('button', { name: '提交任务' }));
    const firstCommands = transports[0]!.commands.filter((command) => command.kind === 'prompt');
    expect(firstCommands).toHaveLength(1);
    const first = firstCommands[0]!;
    expect(first.commandId).toMatch(/^[A-Za-z0-9._:-]{1,200}$/);
    expect(first.idempotencyKey).toMatch(/^[A-Za-z0-9._:-]{1,200}$/);
    expect(first.commandId).not.toContain('继续实现登录页');
    expect(first.idempotencyKey).not.toContain('继续实现登录页');
    expect(() => encodePiClientFrame(frame('client.command', {
      command_id: first.commandId,
      idempotency_key: first.idempotencyKey,
      kind: 'prompt',
      data: { content: '继续实现登录页' },
    } satisfies PiClientCommandPayload))).not.toThrow();

    await act(async () => {
      transports[0]!.emitReceipt(frame('server.receipt', {
        command_id: first.commandId,
        idempotency_key: first.idempotencyKey,
        kind: 'prompt',
        state: 'completed',
        duplicate: false,
        result: { accepted: true },
      }));
    });
    await userEvent.click(screen.getByRole('button', { name: '提交任务' }));
    const promptCommands = transports[0]!.commands.filter((command) => command.kind === 'prompt');
    expect(promptCommands).toHaveLength(2);
    expect(promptCommands[1]!.commandId).not.toBe(first.commandId);
    act(() => controller.stop());
  });

  it('keeps every mutating command disabled until a current authoritative live snapshot exists', async () => {
    const { controller } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    expect(screen.getByLabelText('提交任务')).toBeDisabled();
    expect(screen.getByRole('button', { name: /停止当前任务/ })).toBeDisabled();
    act(() => controller.stop());
  });
});

describe('Pi create intent bind and initial prompt', () => {
  it('creates once, promotes to bind, and prompts only after the bound snapshot', async () => {
    const { controller, transports, tickets, timers } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId={null}
        controller={controller}
        verifiedWorkspaceId="workspace-1"
        initialCreatePrompt="构建登录页"
      />,
    );
    await userEvent.click(screen.getByRole('button', { name: '提交任务' }));
    expect(tickets[0]).toEqual({ intent: 'create', workspace_id: 'workspace-1' });
    expect(transports[0]!.commands.filter((command) => command.kind === 'session.create')).toHaveLength(1);
    expect(transports[0]!.commands.filter((command) => command.kind === 'prompt')).toHaveLength(0);

    await act(async () => {
      const createCommand = transports[0]!.commands[0]!;
      transports[0]!.emitReceipt(frame('server.receipt', {
        command_id: createCommand.commandId,
        idempotency_key: createCommand.idempotencyKey,
        kind: 'session.create',
        state: 'completed',
        duplicate: false,
        result: { id: 'session-created' },
      }, 'generation-1', 'session-created'));
    });
    await act(async () => {
      transports[0]!.emitSnapshot(snapshotFrame(-1, projection(-1), 'generation-1', 'session-created'));
    });
    await waitFor(() => {
      expect(uniqueCommands(transports[0]!.commands, 'prompt')).toHaveLength(1);
    });

    await act(async () => {
      transports[0]!.handlers.onConnectionChange?.('closed', 0);
    });
    await act(async () => {
      timers.runNext();
      await Promise.resolve();
    });
    expect(tickets[1]).toEqual({
      intent: 'bind',
      workspace_id: 'workspace-1',
      session_id: 'session-created',
    });
    expect(uniqueCommands(transports.flatMap((transport) => transport.commands), 'session.create')).toHaveLength(1);
    expect(uniqueCommands(transports.flatMap((transport) => transport.commands), 'prompt')).toHaveLength(1);
    act(() => controller.stop());
  });

  it('does not create or prompt again after a duplicate create receipt', async () => {
    const { controller, transports } = controllerFixture();
    const view = render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId={null}
        controller={controller}
        verifiedWorkspaceId="workspace-1"
        initialCreatePrompt="构建登录页"
      />,
    );
    await userEvent.click(screen.getByRole('button', { name: '提交任务' }));
    const createCommand = transports[0]!.commands[0]!;
    await act(async () => {
      transports[0]!.emitReceipt(frame('server.receipt', {
        command_id: createCommand.commandId,
        idempotency_key: createCommand.idempotencyKey,
        kind: 'session.create',
        state: 'completed',
        duplicate: false,
        result: { id: 'session-created' },
      }, 'generation-1', 'session-created'));
      transports[0]!.emitSnapshot(snapshotFrame(-1, projection(-1), 'generation-1', 'session-created'));
    });
    await waitFor(() => {
      expect(uniqueCommands(transports[0]!.commands, 'prompt')).toHaveLength(1);
    });
    await act(async () => {
      transports[0]!.emitReceipt(frame('server.receipt', {
        command_id: createCommand.commandId,
        idempotency_key: createCommand.idempotencyKey,
        kind: 'session.create',
        state: 'completed',
        duplicate: true,
        result: { id: 'session-created' },
      }, 'generation-1', 'session-created'));
    });
    view.rerender(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId={null}
        controller={controller}
        verifiedWorkspaceId="workspace-1"
        initialCreatePrompt="构建登录页"
      />,
    );
    expect(uniqueCommands(transports[0]!.commands, 'session.create')).toHaveLength(1);
    expect(uniqueCommands(transports[0]!.commands, 'prompt')).toHaveLength(1);
    act(() => controller.stop());
  });
});
