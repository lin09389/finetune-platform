/**
 * Task 15E – Pi Workbench quality, performance, and accessibility tests.
 *
 * These tests are written FIRST to capture red lights before the minimal
 * production fixes are applied.  Each describe block maps to one Task 15E
 * objective.
 */
import { act, render, renderHook, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { AgentClientTicketGrant } from '../services/agentClientApi';
import type { WorkspaceSummary } from '../services/api';
import {
  PiWorkbenchController,
  type PiWorkbenchTransport,
  type PiWorkbenchTransportFactory,
} from '../agent/runtime/piWorkbenchController';
import { usePiWorkbench } from '../agent/runtime/usePiWorkbench';
import PiAgentWorkbench from '../agent/workbench/PiAgentWorkbench';
import PiSessionTimeline from '../agent/components/PiSessionTimeline';

const apiMocks = vi.hoisted(() => ({
  listWorkspaces: vi.fn(),
  validateWorkspacePath: vi.fn(),
}));

// ---------------------------------------------------------------------------
// API mocks – PiAgentWorkbench imports listWorkspaces / validateWorkspacePath
// ---------------------------------------------------------------------------
vi.mock('../services/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../services/api')>()),
  listWorkspaces: apiMocks.listWorkspaces,
  validateWorkspacePath: apiMocks.validateWorkspacePath,
}));

vi.mock('../services/agentClientApi', () => ({
  issueAgentClientTicket: vi.fn(async () => {
    throw new Error('ticket_unavailable');
  }),
  agentClientWebSocketUrl: () => 'ws://example.test/agent-client/ws',
}));

function workspace(id: string, localPath = `C:/repo/${id}`): WorkspaceSummary {
  return {
    id,
    name: id === 'workspace-1' ? 'Demo workspace' : 'Second workspace',
    local_path: localPath,
    created_at: '2026-08-14T00:00:00Z',
    updated_at: '2026-08-14T00:00:00Z',
    document_count: 0,
    vector_count: 0,
    status: 'active',
  };
}

function validWorkspacePath() {
  return {
    ok: true,
    resolved_path: 'C:/repo/workspace-1',
    allowed: true,
    exists: true,
    is_dir: true,
    needs_register: false,
    message: null,
    error_code: null,
  };
}

beforeEach(() => {
  apiMocks.listWorkspaces.mockResolvedValue([]);
  apiMocks.validateWorkspacePath.mockResolvedValue(validWorkspacePath());
});

// ---------------------------------------------------------------------------
// Controller fixture – identical pattern to existing Pi test suites
// ---------------------------------------------------------------------------
type ControllerHandlers = NonNullable<Parameters<PiWorkbenchTransportFactory>[0]['handlers']>;

function grant(): AgentClientTicketGrant {
  return {
    schema_version: 'agent.client.v2',
    protocol: 'agent.client.v2',
    ticket: 'opaque-ticket-not-public-state',
    generation: 'generation-1',
    expires_at: '2026-08-14T01:03:03Z',
    websocket_path: '/agent-client/ws',
  };
}

class FakeTransport implements PiWorkbenchTransport {
  closed = false;
  readonly handlers: ControllerHandlers;

  constructor(handlers: ControllerHandlers) {
    this.handlers = handlers;
  }

  async connect(): Promise<void> {
    if (this.closed) return;
    this.handlers.onConnectionChange?.('open', 0);
  }

  close(): void {
    this.closed = true;
  }

  sendCommand(
    _kind: string,
    _data: Record<string, unknown>,
    identity: { commandId: string; idempotencyKey: string },
  ) {
    return identity;
  }

  acknowledge(): void {}
  requestResync(): void {}
}

function controllerFixture() {
  const transports: FakeTransport[] = [];
  const factory: PiWorkbenchTransportFactory = (options) => {
    const transport = new FakeTransport(options.handlers);
    transports.push(transport);
    return transport;
  };
  const controller = new PiWorkbenchController({
    transportFactory: factory,
    ticketIssuer: async () => grant(),
    idGenerator: (prefix) => `${prefix}-stable`,
    maxReconnectAttempts: 0,
  });
  return { controller, transports };
}

// ---------------------------------------------------------------------------
// 1. Accessibility
// ---------------------------------------------------------------------------
describe('Task 15E accessibility', () => {
  it('exposes a page-level heading for assistive technology', async () => {
    const { controller } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-pi"
        controller={controller}
      />,
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    // The page title must be a real heading so screen-reader users can
    // navigate to it with the heading shortcut.
    expect(screen.getByRole('heading', { level: 1 })).toBeInTheDocument();
    act(() => controller.stop());
  });

  it('marks only the authoritative current session in the session navigation', () => {
    const { controller } = controllerFixture();
    render(
      <PiAgentWorkbench
        workspaceId="workspace-1"
        sessionId="session-current"
        sessions={[
          {
            id: 'session-old',
            title: '旧会话',
            displayTitle: '旧会话',
            status: 'idle',
            agentId: 'build',
            updatedAt: '2026-08-14T00:00:00Z',
            preferences: { pinned: false, archived: false },
          },
          {
            id: 'session-current',
            title: '当前会话',
            displayTitle: '当前会话',
            status: 'idle',
            agentId: 'build',
            updatedAt: '2026-08-14T00:00:00Z',
            preferences: { pinned: false, archived: false },
          },
        ]}
        controller={controller}
      />,
    );

    expect(screen.getByRole('button', { name: '当前会话' })).toHaveAttribute('aria-current', 'page');
    expect(screen.getByRole('button', { name: '旧会话' })).not.toHaveAttribute('aria-current');
    act(() => controller.stop());
  });

  it('restores keyboard focus to the prompt after a successful workspace confirmation', async () => {
    const user = userEvent.setup();
    const { controller } = controllerFixture();
    apiMocks.listWorkspaces.mockResolvedValue([workspace('workspace-1')]);
    apiMocks.validateWorkspacePath.mockResolvedValue(validWorkspacePath());
    render(<PiAgentWorkbench workspaceId={null} sessionId={null} controller={controller} />);

    const select = await screen.findByRole('combobox', { name: '选择工作区' });
    await waitFor(() => expect(select.querySelector('option[value="workspace-1"]')).toBeInTheDocument());
    await user.selectOptions(select, 'workspace-1');
    const confirm = screen.getByRole('button', { name: '确认工作区' });
    confirm.focus();
    await user.keyboard('{Enter}');

    await waitFor(() => expect(screen.getByLabelText('提交任务')).toHaveFocus());
    act(() => controller.stop());
  });

  it('associates workspace validation errors with the select and clears the relation after reselection', async () => {
    const user = userEvent.setup();
    const { controller } = controllerFixture();
    apiMocks.listWorkspaces.mockResolvedValue([workspace('workspace-1'), workspace('workspace-2')]);
    apiMocks.validateWorkspacePath.mockResolvedValueOnce({
      ...validWorkspacePath(),
      ok: false,
      resolved_path: null,
      allowed: false,
      exists: false,
      is_dir: false,
      message: '路径不可用',
      error_code: 'path_invalid',
    });
    render(<PiAgentWorkbench workspaceId={null} sessionId={null} controller={controller} />);

    const select = await screen.findByRole('combobox', { name: '选择工作区' });
    await waitFor(() => expect(select.querySelector('option[value="workspace-1"]')).toBeInTheDocument());
    await user.selectOptions(select, 'workspace-1');
    await user.click(screen.getByRole('button', { name: '确认工作区' }));
    const error = await screen.findByRole('alert');
    const errorId = error.getAttribute('id');
    expect(errorId).toBeTruthy();
    expect(select).toHaveAttribute('aria-invalid', 'true');
    expect(select).toHaveAttribute('aria-describedby', errorId!);
    expect(document.getElementById(errorId!)).toBe(error);

    await user.selectOptions(select, 'workspace-2');
    expect(select).not.toHaveAttribute('aria-invalid');
    expect(select).not.toHaveAttribute('aria-describedby');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    act(() => controller.stop());
  });

  it('does not let disabled approval controls send through mouse or keyboard', async () => {
    const user = userEvent.setup();
    const onApprove = vi.fn();
    render(
      <PiSessionTimeline
        entries={[{
          id: 'approval-row',
          kind: 'approval',
          status: 'pending',
          title: '需要确认',
          approvalPartId: 'part-1',
        }]}
        commandsDisabled
        onApprove={onApprove}
      />,
    );
    const approve = screen.getByRole('button', { name: /批\s*准/ });
    expect(approve).toBeDisabled();
    approve.focus();
    await user.keyboard('{Enter}');
    await user.click(approve);
    expect(onApprove).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// 2. Performance – referential stability of the actions bag
// ---------------------------------------------------------------------------
describe('Task 15E performance', () => {
  it('returns referentially stable actions across re-renders', () => {
    const { controller } = controllerFixture();
    const { result, rerender } = renderHook(() => usePiWorkbench({ controller }));
    const first = result.current.actions;
    rerender();
    // The actions object must be memoised so that memo-wrapped children
    // (PiSessionTimeline, PiSessionTree, …) are not re-rendered on every
    // parent state tick.
    expect(result.current.actions).toBe(first);
    act(() => controller.stop());
  });

  it('keeps one transport across an unrelated parent rerender, closes it on scope switch, and closes on unmount', async () => {
    const { controller, transports } = controllerFixture();
    const view = renderHook(
      ({ sessionId, tick }: { sessionId: string; tick: number }) => {
        void tick;
        return usePiWorkbench({
          controller,
          scope: { workspaceId: 'workspace-1', sessionId },
          autoConnect: true,
        });
      },
      { initialProps: { sessionId: 'session-1', tick: 0 } },
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(transports).toHaveLength(1);
    expect(transports[0]).not.toBeUndefined();

    view.rerender({ sessionId: 'session-1', tick: 1 });
    await act(async () => {
      await Promise.resolve();
    });
    expect(transports).toHaveLength(1);

    view.rerender({ sessionId: 'session-2', tick: 2 });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(transports).toHaveLength(2);
    expect(transports[0]?.closed).toBe(true);
    expect(transports[1]?.closed).toBe(false);

    view.unmount();
    expect(transports[1]?.closed).toBe(true);
  });
});
