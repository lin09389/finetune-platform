import { act, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AgentSession } from '../services/api';
import type { AgentRuntimePersistence } from '../agent/runtime/useAgentWorkbench';
import { agentTransport } from '../agent/transport/agentTransport';
import AgentWorkbenchRoute from '../agent/workbench/AgentWorkbenchRoute';
import PiAgentWorkbench from '../agent/workbench/PiAgentWorkbench';
import {
  PiWorkbenchController,
  type PiWorkbenchTransport,
  type PiWorkbenchTransportFactory,
} from '../agent/runtime/piWorkbenchController';

const apiMocks = vi.hoisted(() => ({
  getAgentSession: vi.fn(),
}));

vi.mock('../services/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../services/api')>()),
  getAgentSession: apiMocks.getAgentSession,
}));

vi.mock('../services/agentClientApi', () => ({
  issueAgentClientTicket: vi.fn(async () => {
    throw Object.assign(new Error('ticket_unavailable'), { code: 'ticket_unavailable' });
  }),
  agentClientWebSocketUrl: () => 'ws://example.test/agent-client/ws',
}));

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

describe('Pi Build never starts legacy SSE', () => {
  let EventSourceMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    apiMocks.getAgentSession.mockReset();
    EventSourceMock = vi.fn();
    vi.stubGlobal('EventSource', EventSourceMock);
    vi.spyOn(agentTransport, 'connectStream').mockReturnValue({ close: vi.fn() });
    vi.spyOn(agentTransport, 'connectGlobalStream').mockReturnValue({ close: vi.fn() });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('opens only the Pi Workbench owner for a strict Pi Build session', async () => {
    apiMocks.getAgentSession.mockResolvedValue(sessionFacts());
    render(<AgentWorkbenchRoute persistence={persistence('session-pi')} />);
    expect(await screen.findByTestId('pi-agent-workbench')).toBeInTheDocument();
    expect(screen.queryByTestId('legacy-agent-workbench')).not.toBeInTheDocument();
  });

  it('does not call connectAgentSessionStream on the Pi branch', async () => {
    apiMocks.getAgentSession.mockResolvedValue(sessionFacts());
    render(<AgentWorkbenchRoute persistence={persistence('session-pi')} />);
    await screen.findByTestId('pi-agent-workbench');
    expect(agentTransport.connectStream).not.toHaveBeenCalled();
  });

  it('does not call connectGlobalAgentSessionStream on the Pi branch', async () => {
    apiMocks.getAgentSession.mockResolvedValue(sessionFacts());
    render(<AgentWorkbenchRoute persistence={persistence('session-pi')} />);
    await screen.findByTestId('pi-agent-workbench');
    expect(agentTransport.connectGlobalStream).not.toHaveBeenCalled();
  });

  it('does not construct EventSource on the Pi branch', async () => {
    apiMocks.getAgentSession.mockResolvedValue(sessionFacts());
    render(<AgentWorkbenchRoute persistence={persistence('session-pi')} />);
    await screen.findByTestId('pi-agent-workbench');
    expect(EventSourceMock).not.toHaveBeenCalled();
  });

  it('still does not construct EventSource when the Pi ticket/connect fails', async () => {
    apiMocks.getAgentSession.mockResolvedValue(sessionFacts());
    render(<AgentWorkbenchRoute persistence={persistence('session-pi')} />);
    await screen.findByTestId('pi-agent-workbench');
    await waitFor(() => {
      expect(EventSourceMock).not.toHaveBeenCalled();
    });
    expect(agentTransport.connectStream).not.toHaveBeenCalled();
    expect(agentTransport.connectGlobalStream).not.toHaveBeenCalled();
  });

  it('never mounts Pi and legacy owners in the same composition', async () => {
    apiMocks.getAgentSession.mockResolvedValue(sessionFacts());
    const view = render(<AgentWorkbenchRoute persistence={persistence('session-pi')} />);
    await screen.findByTestId('pi-agent-workbench');
    expect(screen.queryByTestId('legacy-agent-workbench')).not.toBeInTheDocument();
    view.unmount();

    apiMocks.getAgentSession.mockResolvedValue(sessionFacts({
      id: 'session-legacy',
      task_mode: 'hybrid',
      metadata: { runtime_provider: 'deepagents' },
    }));
    render(<AgentWorkbenchRoute persistence={persistence('session-legacy')} />);
    expect(await screen.findByTestId('workbench-route-legacy-disabled')).toBeInTheDocument();
    expect(screen.queryByTestId('pi-agent-workbench')).not.toBeInTheDocument();
  });
});

describe('Pi Workbench transport failure stays on the public socket', () => {
  it('records a single WebSocket-backed transport and never constructs EventSource after connect failure', async () => {
    const EventSourceMock = vi.fn();
    vi.stubGlobal('EventSource', EventSourceMock);
    const transports: PiWorkbenchTransport[] = [];
    const factory: PiWorkbenchTransportFactory = (options) => {
      const transport: PiWorkbenchTransport = {
        async connect() {
          options.handlers.onConnectionChange?.('connecting', 0);
          throw new Error('socket failed');
        },
        close() {},
        sendCommand(_kind, _data, identity) {
          return identity;
        },
        acknowledge() {},
        requestResync() {},
      };
      transports.push(transport);
      return transport;
    };
    const controller = new PiWorkbenchController({
      transportFactory: factory,
      ticketIssuer: async () => {
        throw new Error('ticket_unavailable');
      },
      maxReconnectAttempts: 0,
    });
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
    expect(transports).toHaveLength(1);
    expect(EventSourceMock).not.toHaveBeenCalled();
    act(() => {
      controller.stop();
    });
    vi.unstubAllGlobals();
  });
});
