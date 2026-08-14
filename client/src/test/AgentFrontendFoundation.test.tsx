import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import fs from 'node:fs';
import path from 'node:path';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import AgentTaskContextBar from '../agent/components/AgentTaskContextBar';
import AgentSessionRail from '../agent/components/AgentSessionRail';
import AgentWorkbenchRoute from '../agent/workbench/AgentWorkbenchRoute';
import {
  decodeAgentSessionEvent,
  selectTrainingActivity,
} from '../agent/protocol/agentProtocol';
import { agentRuntimeReducer, initialAgentRuntimeState, type RecentAgentSession } from '../agent/runtime/agentRuntime';
import { selectTimeline } from '../agent/selectors/workbenchSelectors';
import type { AgentTransport } from '../agent/transport/agentTransport';
import type { AgentSession, AgentSessionCreate } from '../services/api';
import baselineFixture from '../agent/testing/fixtures/agent-session-baseline.json';
import {
  AGENT_PROTOCOL_BASELINE_VERSION,
  REQUIRED_STREAM_ENVELOPE_FIELDS,
  type AgentProtocolBaselineFixture,
} from '../agent/protocol/foundation';

const workspaceApiMocks = vi.hoisted(() => ({
  listWorkspaces: vi.fn(),
  validateWorkspacePath: vi.fn(),
}));

vi.mock('../services/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('../services/api')>(),
  listWorkspaces: workspaceApiMocks.listWorkspaces,
  validateWorkspacePath: workspaceApiMocks.validateWorkspacePath,
}));

const agentRoot = path.resolve(process.cwd(), 'src/agent');
const forbiddenImports = [
  /pages\/ChatNew/,
  /pages\/chatNew/,
  /hooks\/chat/,
  /components\/chat/,
  /store\/chatStore/,
];

function isolatedTransport(): AgentTransport {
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

function agentSessionFixture(): AgentSession {
  return {
    id: 'session-demo',
    agent_id: 'build',
    status: 'idle',
    title: 'Demo task',
    project_path: 'C:/repo/demo',
    workspace_id: 'ws_demo',
    task_mode: 'hybrid',
    parts: [],
    preferences: { pinned: false, archived: false },
    created_at: '2026-07-10T00:00:00Z',
    updated_at: '2026-07-10T00:00:00Z',
  };
}

function sourceFiles(directory: string): string[] {
  return fs.readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const target = path.join(directory, entry.name);
    if (entry.isDirectory()) return sourceFiles(target);
    return /\.(ts|tsx)$/.test(entry.name) ? [target] : [];
  });
}

describe('Agent frontend Phase 1 foundation', () => {
  beforeEach(() => {
    localStorage.clear();
    workspaceApiMocks.validateWorkspacePath.mockResolvedValue({
      ok: true,
      resolved_path: 'C:/repo/demo',
      allowed: true,
      exists: true,
      is_dir: true,
      needs_register: false,
      message: null,
      error_code: null,
    });
    workspaceApiMocks.listWorkspaces.mockResolvedValue([
      { id: 'ws_demo', name: 'Demo project', local_path: 'C:/repo/demo', status: 'active' },
    ]);
  });

  it('shows the selected Workspace and task mode before creating a task', () => {
    const onWorkspaceChange = vi.fn();
    const onModeChange = vi.fn();
    render(
      <AgentTaskContextBar
        workspace={{ id: 'ws_demo', label: 'Demo project', projectPath: 'C:/repo/demo' }}
        mode="hybrid"
        onWorkspaceChange={onWorkspaceChange}
        onModeChange={onModeChange}
      />,
    );

    expect(screen.getByRole('button', { name: /Demo project/ })).toBeInTheDocument();
    expect(screen.getByLabelText('任务模式')).toHaveValue('hybrid');
    fireEvent.change(screen.getByLabelText('任务模式'), { target: { value: 'train' } });
    expect(onModeChange).toHaveBeenCalledWith('train');
  });

  it('exposes the workspace task-context client contract', () => {
    const request: AgentSessionCreate = {
      agent_id: 'build',
      workspace_id: 'ws_demo',
      task_mode: 'hybrid',
    };
    const response = {
      id: 'session-demo',
      agent_id: 'build',
      status: 'idle',
      title: 'Demo',
      workspace_id: request.workspace_id,
      task_mode: request.task_mode,
      parts: [],
      preferences: { pinned: false, archived: false },
      created_at: '2026-07-10T00:00:00',
      updated_at: '2026-07-10T00:00:00',
    } satisfies AgentSession;

    expect(response.workspace_id).toBe('ws_demo');
    expect(response.task_mode).toBe('hybrid');
  });

  it('renders the independent Pi Workbench shell for a clean user', async () => {
    const transport = isolatedTransport();
    render(
      <MemoryRouter
        initialEntries={['/agent']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <AgentWorkbenchRoute
          transport={transport}
          persistence={{
            read: () => ({ version: 1, activeSessionId: null, sessions: [] }),
            write: vi.fn(),
          }}
        />
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByTestId('pi-agent-workbench')).toBeInTheDocument());
    expect(screen.getByText('Agent 工作台')).toBeInTheDocument();
    expect(screen.getByText('Train 已禁用')).toBeInTheDocument();
    expect(screen.getByText('Hybrid 已禁用')).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: '选择工作区' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '确认工作区' })).toBeDisabled();
    expect(transport.listAgents).not.toHaveBeenCalled();
    expect(transport.connectStream).not.toHaveBeenCalled();
    expect(transport.connectGlobalStream).not.toHaveBeenCalled();
  });

  it('enables the Pi Build composer only after confirming the Workspace', async () => {
    const transport = isolatedTransport();

    render(
      <MemoryRouter initialEntries={['/agent']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <AgentWorkbenchRoute transport={transport} persistence={{ read: () => ({ version: 1, activeSessionId: null, sessions: [] }), write: vi.fn() }} />
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByRole('combobox', { name: '选择工作区' })).toBeInTheDocument(), { timeout: 5000 });
    fireEvent.change(screen.getByRole('combobox', { name: '选择工作区' }), { target: { value: 'ws_demo' } });
    fireEvent.click(screen.getByRole('button', { name: '确认工作区' }));
    await waitFor(() => expect(screen.getByLabelText('提交任务')).toBeEnabled(), { timeout: 5000 });
    expect(screen.getByRole('button', { name: '新建 Pi Build' })).toBeInTheDocument();
    expect(transport.createSession).not.toHaveBeenCalled();
  }, 15000);

  it('blocks a new Build task until a Workspace has been confirmed', async () => {
    workspaceApiMocks.validateWorkspacePath.mockResolvedValueOnce({
      ok: false,
      resolved_path: null,
      allowed: false,
      exists: false,
      is_dir: false,
      needs_register: false,
      message: '路径不存在。',
      error_code: 'path_missing',
    });
    const transport = isolatedTransport();
    render(
      <MemoryRouter initialEntries={['/agent']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <AgentWorkbenchRoute transport={transport} persistence={{ read: () => ({ version: 1, activeSessionId: null, sessions: [] }), write: vi.fn() }} />
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByRole('combobox', { name: '选择工作区' })).toBeInTheDocument(), { timeout: 5000 });
    fireEvent.change(screen.getByRole('combobox', { name: '选择工作区' }), { target: { value: 'ws_demo' } });
    fireEvent.click(screen.getByRole('button', { name: '确认工作区' }));
    await waitFor(() => expect(screen.getByRole('button', { name: '确认工作区' })).toBeInTheDocument(), { timeout: 5000 });
    expect(screen.getByRole('button', { name: '提交任务' })).toBeDisabled();
    expect(transport.createSession).not.toHaveBeenCalled();
  }, 15000);

  it('decodes task context as a compact timeline item without exposing the project path', () => {
    const session = agentSessionFixture();
    const event = decodeAgentSessionEvent({
      id: 'evt-context',
      session_id: session.id,
      event_type: 'task_context_initialized',
      message: 'Task context initialized',
      payload: {
        workspace_id: 'ws_demo',
        workspace_label: 'Demo project',
        task_mode: 'hybrid',
      },
      created_at: '2026-07-10T00:00:01Z',
      session_status: 'idle',
    });

    expect(event).not.toBeNull();
    const next = agentRuntimeReducer(
      { ...initialAgentRuntimeState, activeSessionId: session.id, session },
      { type: 'stream_event', event: event! },
    );
    const context = selectTimeline(next).find((item) => item.type === 'task_context');

    expect(next.unknownEvents).toEqual([]);
    expect(context).toMatchObject({
      title: '任务上下文',
      content: '工作区：Demo project · Hybrid',
      payload: { workspace_id: 'ws_demo', workspace_label: 'Demo project', task_mode: 'hybrid' },
    });
    expect(JSON.stringify(context)).not.toContain('C:/repo/demo');
  });

  it('shows a mode badge only for sessions that carry task context', () => {
    const oldSession: RecentAgentSession = {
      id: 'legacy-session',
      title: 'Legacy session',
      displayTitle: 'Legacy session',
      status: 'completed',
      agentId: 'build',
      updatedAt: '2026-07-10T00:00:00Z',
      preferences: { pinned: false, archived: false },
    };
    const contextualSession: RecentAgentSession = {
      ...oldSession,
      id: 'contextual-session',
      title: 'Contextual session',
      displayTitle: 'Contextual session',
      taskMode: 'hybrid',
    };

    render(
      <AgentSessionRail
        sessions={[oldSession, contextualSession]}
        activeSessionId={null}
        onNew={vi.fn()}
        onSelect={vi.fn()}
      />,
    );

    expect(screen.getByText('Hybrid')).toBeInTheDocument();
    expect(screen.getAllByText('Legacy session')).toHaveLength(1);
    expect(screen.queryAllByText('Build')).toHaveLength(0);
  });

  it('keeps the sanitized baseline fixture aligned with the stream envelope', () => {
    const fixture = baselineFixture as AgentProtocolBaselineFixture;
    expect(fixture.fixture_version).toBe(AGENT_PROTOCOL_BASELINE_VERSION);
    expect(fixture.source.sanitized).toBe(true);
    expect(fixture.events.length).toBeGreaterThanOrEqual(4);
    for (const event of [fixture.snapshot, ...fixture.events]) {
      for (const field of REQUIRED_STREAM_ENVELOPE_FIELDS) {
        expect(event).toHaveProperty(field);
      }
    }
    expect(fixture.events.some((event) => event.event_type === 'permission_asked')).toBe(true);
    expect(fixture.events.some((event) => event.event_type === 'loop_guard_triggered')).toBe(true);
  });

  it('decodes only complete, display-safe training activity projections', () => {
    const base = {
      id: 'part-training',
      type: 'tool_result',
      status: 'completed',
      payload: {},
    };

    expect(selectTrainingActivity({
      ...base,
      payload: {
        training_activity: {
          kind: 'proposal',
          source_tool: 'propose_training',
          proposal_id: 'proposal-1',
          status: 'warning',
          summary: '显存余量有限，但可以开始训练。',
          model_id: 'tiny-model',
          dataset_id: 'tiny-dataset',
          blockers: [],
          warnings: ['建议降低 batch size'],
        },
      },
    })).toMatchObject({
      kind: 'proposal', proposalId: 'proposal-1', status: 'warning', modelId: 'tiny-model',
    });

    expect(selectTrainingActivity({
      ...base,
      payload: {
        training_activity: {
          kind: 'submission',
          source_tool: 'submit_training',
          proposal_id: 'proposal-1',
          task_id: 'task-1',
          status: 'submitted',
          summary: '已提交训练任务。',
        },
      },
    })).toMatchObject({
      kind: 'submission', proposalId: 'proposal-1', taskId: 'task-1', status: 'submitted',
    });

    expect(selectTrainingActivity({
      ...base,
      payload: {
        training_activity: {
          kind: 'run_summary',
          source_tool: 'get_training_summary',
          task_id: 'task-1',
          status: 'completed',
          summary: '训练已完成。',
          final_loss: 0.18,
          elapsed_time: 125,
        },
      },
    })).toMatchObject({
      kind: 'run_summary', taskId: 'task-1', finalLoss: 0.18, elapsedSeconds: 125,
    });
  });

  it('falls back to generic tool activity when a training projection is malformed', () => {
    const item = {
      id: 'part-untrusted-training',
      type: 'tool_result',
      status: 'completed',
      payload: {
        training_activity: {
          kind: 'proposal',
          source_tool: 'submit_training',
          proposal_id: 42,
          status: 'ready',
          summary: ['not a safe summary'],
          output_path: 'C:/private/output',
        },
      },
    };

    expect(selectTrainingActivity(item)).toBeNull();
  });

  it('decodes the additive live training progress projection without retaining unknown fields', () => {
    const base = {
      id: 'part-live-training',
      type: 'tool_result',
      status: 'running',
      payload: {
        training_activity: {
          kind: 'run_summary',
          source_tool: 'get_training_summary',
          task_id: 'task-live',
          status: 'running',
          summary: '训练正在进行。',
          phase: 'training',
          step: 37,
          total_steps: 100,
          epoch: 2,
          loss: 0.1825,
          elapsed_time: 125,
          eta: 215,
          updated_at: '2026-07-11T10:00:00Z',
          artifact_available: false,
          output_path: 'C:/private/checkpoints/step-37',
        },
      },
    };

    expect(selectTrainingActivity(base)).toMatchObject({
      kind: 'run_summary',
      taskId: 'task-live',
      phase: 'training',
      step: 37,
      totalSteps: 100,
      epoch: 2,
      loss: 0.1825,
      elapsedSeconds: 125,
      etaSeconds: 215,
      updatedAt: '2026-07-11T10:00:00Z',
      artifactAvailable: false,
    });
    expect(selectTrainingActivity(base)).not.toHaveProperty('outputPath');
  });

  it('keeps partial progress indeterminate, accepts a terminal artifact flag, and falls back for invalid metrics', () => {
    const makeProjection = (overrides: Record<string, unknown>) => ({
      id: 'part-training-progress',
      type: 'tool_result',
      status: 'completed',
      payload: {
        training_activity: {
          kind: 'run_summary',
          source_tool: 'get_training_summary',
          task_id: 'task-progress',
          status: 'completed',
          summary: '训练状态已更新。',
          ...overrides,
        },
      },
    });

    expect(selectTrainingActivity(makeProjection({ phase: 'loading', total_steps: 0 }))).toMatchObject({
      phase: 'loading', totalSteps: 0,
    });
    expect(selectTrainingActivity(makeProjection({ artifact_available: true }))).toMatchObject({
      artifactAvailable: true,
    });
    expect(selectTrainingActivity(makeProjection({ step: -1 }))).toBeNull();
    expect(selectTrainingActivity(makeProjection({ loss: Number.NaN }))).toBeNull();
    expect(selectTrainingActivity(makeProjection({ eta: 'soon' }))).toBeNull();
    expect(selectTrainingActivity(makeProjection({ artifact_available: 'yes' }))).toBeNull();
  });

  it('prevents the rewrite foundation from importing legacy Agent orchestration', () => {
    const violations = sourceFiles(agentRoot).flatMap((file) => {
      const source = fs.readFileSync(file, 'utf8').replace(/\\/g, '/');
      return forbiddenImports
        .filter((pattern) => pattern.test(source))
        .map((pattern) => `${path.relative(agentRoot, file)} -> ${pattern}`);
    });

    expect(violations).toEqual([]);
  });
});
