/**
 * Task 15E – Pi Workbench quality, performance, and accessibility tests.
 *
 * These tests are written FIRST to capture red lights before the minimal
 * production fixes are applied.  Each describe block maps to one Task 15E
 * objective.
 */
import { act, render, renderHook, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { AgentClientTicketGrant } from '../services/agentClientApi';
import {
  PiWorkbenchController,
  type PiWorkbenchTransport,
  type PiWorkbenchTransportFactory,
} from '../agent/runtime/piWorkbenchController';
import { usePiWorkbench } from '../agent/runtime/usePiWorkbench';
import PiAgentWorkbench from '../agent/workbench/PiAgentWorkbench';

// ---------------------------------------------------------------------------
// API mocks – PiAgentWorkbench imports listWorkspaces / validateWorkspacePath
// ---------------------------------------------------------------------------
vi.mock('../services/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../services/api')>()),
  listWorkspaces: vi.fn().mockResolvedValue([]),
  validateWorkspacePath: vi.fn().mockResolvedValue({
    ok: true,
    resolved_path: 'C:/repo/demo',
    allowed: true,
    exists: true,
    is_dir: true,
    needs_register: false,
    message: null,
    error_code: null,
  }),
}));

vi.mock('../services/agentClientApi', () => ({
  issueAgentClientTicket: vi.fn(async () => {
    throw new Error('ticket_unavailable');
  }),
  agentClientWebSocketUrl: () => 'ws://example.test/agent-client/ws',
}));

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
});
