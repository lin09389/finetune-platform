import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ComponentProps } from 'react';
import { VirtuosoMockContext } from 'react-virtuoso';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import CodingWorkbenchShell from '../agent/workbench/CodingWorkbenchShell';
import type { RecentAgentSession } from '../agent/runtime/agentRuntime';
import {
  getAgentClientGitSnapshot,
  resolveAgentClientGitAction,
  runAgentClientGitAction,
  type AgentClientGitSnapshot,
} from '../services/api';

vi.mock('../services/api', async (load) => {
  const actual = await load<typeof import('../services/api')>();
  return {
    ...actual,
    getAgentClientGitSnapshot: vi.fn(),
    getAgentClientTimeline: vi.fn(),
    resolveAgentClientGitAction: vi.fn(),
    runAgentClientGitAction: vi.fn(),
  };
});

const active: RecentAgentSession = {
  id: 'session-active', title: 'Implement review dock', displayTitle: 'Implement review dock',
  status: 'running', agentId: 'build', taskMode: 'build', updatedAt: '2026-08-19T00:00:00Z',
  preferences: { pinned: false, archived: false },
};

const archived: RecentAgentSession = {
  ...active, id: 'session-archived', displayTitle: 'Old task', title: 'Old task',
  preferences: { pinned: false, archived: true },
};

const snapshot: AgentClientGitSnapshot = {
  head: 'a'.repeat(40), branch: 'codex/workbench', ahead: 1, behind: 0, dirty: true,
  files: [{ path: 'src/app.ts', index_status: ' ', worktree_status: 'M', additions: 2, deletions: 1 }],
  diff: 'diff --git a/src/app.ts b/src/app.ts', diff_truncated: false,
  staged_diff: '', staged_diff_truncated: false, branches: ['codex/workbench', 'main'],
  commits: [], fingerprint: 'b'.repeat(64), index_fingerprint: 'c'.repeat(64),
  content_fingerprint: 'd'.repeat(64), pending_actions: [],
};

function renderShell(overrides: Partial<ComponentProps<typeof CodingWorkbenchShell>> = {}) {
  return render(
    <VirtuosoMockContext.Provider value={{ viewportHeight: 768, itemHeight: 96 }}>
      <CodingWorkbenchShell
        sessionId="session-active"
        sessions={[active, archived]}
        events={[]}
        status="idle"
        connectionLabel="Live"
        pendingApproval={null}
        draft=""
        disabled={false}
        onDraftChange={vi.fn()}
        onSubmit={vi.fn()}
        onCancel={vi.fn()}
        onApprove={vi.fn()}
        {...overrides}
      />
    </VirtuosoMockContext.Provider>,
  );
}

describe('Coding Workbench shell', () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.clearAllMocks();
  });

  it('keeps server sessions searchable and exposes pin, rename, archive, and restore actions', async () => {
    const onUpdateSession = vi.fn();
    renderShell({ onUpdateSession });

    const search = screen.getByRole('textbox', { name: '搜索任务' });
    await userEvent.type(search, 'missing');
    expect(screen.queryByText('Implement review dock')).not.toBeInTheDocument();
    await userEvent.clear(search);
    expect(screen.getByText('Implement review dock')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: '置顶任务' }));
    expect(onUpdateSession).toHaveBeenCalledWith('session-active', { pinned: true });
    await userEvent.click(screen.getByRole('button', { name: '重命名任务' }));
    const rename = screen.getByRole('textbox', { name: '重命名任务' });
    await userEvent.clear(rename);
    await userEvent.type(rename, 'Renamed task{Enter}');
    expect(onUpdateSession).toHaveBeenCalledWith('session-active', { display_title: 'Renamed task' });
    await userEvent.click(screen.getByRole('button', { name: '归档任务' }));
    expect(onUpdateSession).toHaveBeenCalledWith('session-active', { archived: true });

    await userEvent.click(screen.getByRole('button', { name: 'Archived' }));
    expect(screen.getByText('Old task')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: '恢复任务' }));
    expect(onUpdateSession).toHaveBeenCalledWith('session-archived', { archived: false });
  });

  it('runs safe Git actions and consumes the exact persisted approval before discard', async () => {
    let current = snapshot;
    vi.mocked(getAgentClientGitSnapshot).mockImplementation(async () => current);
    vi.mocked(runAgentClientGitAction).mockImplementation(async (_sessionId, action) => {
      if (action.action === 'discard' && !action.approval_part_id) {
        current = {
          ...snapshot,
          pending_actions: [{
            part_id: 'part-git-1', status: 'pending', action: 'discard',
            summary: 'Git discard requires approval', request: { action: 'discard', paths: ['src/app.ts'] },
          }],
        };
        return { state: 'approval_required', part_id: 'part-git-1' };
      }
      if (action.action === 'discard' && action.approval_part_id === 'part-git-1') {
        current = { ...snapshot, dirty: false, files: [], diff: '', pending_actions: [] };
        return { state: 'executed', recovery_id: 'gitrec_123' };
      }
      return { state: 'executed' };
    });
    vi.mocked(resolveAgentClientGitAction).mockResolvedValue({ state: 'approved', part_id: 'part-git-1' });

    renderShell({ enableExternalReads: true });
    await waitFor(() => expect(getAgentClientGitSnapshot).toHaveBeenCalled());
    await userEvent.click(screen.getByRole('tab', { name: /Changes/ }));
    await screen.findByText('src/app.ts');
    await userEvent.click(screen.getByRole('button', { name: 'Stage' }));
    expect(runAgentClientGitAction).toHaveBeenCalledWith('session-active', { action: 'stage', paths: ['src/app.ts'] });

    await userEvent.click(screen.getByRole('button', { name: 'Discard' }));
    await waitFor(() => expect(screen.getByRole('tab', { name: /Approval !/ })).toBeInTheDocument());
    await userEvent.click(screen.getByRole('tab', { name: /Approval !/ }));
    expect(await screen.findByText('Git discard requires approval')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /批\s*准/ }));
    await waitFor(() => expect(resolveAgentClientGitAction).toHaveBeenCalledWith('session-active', 'part-git-1', true));
    expect(runAgentClientGitAction).toHaveBeenCalledWith('session-active', {
      action: 'discard', paths: ['src/app.ts'], approval_part_id: 'part-git-1',
    });

    fireEvent.click(screen.getByRole('tab', { name: /Changes/ }));
    expect(await screen.findByText('Recovery point ready')).toBeInTheDocument();
  });

  it('windows a 10,000-event task instead of mounting the complete history', async () => {
    const events = Array.from({ length: 10_000 }, (_, sequence) => ({
      sequence,
      event_type: 'legacy.activity',
      message: `Activity ${sequence}`,
      payload: {},
      payload_digest: 'a'.repeat(64),
      projection_sequence: sequence,
    }));
    renderShell({ events });
    expect((await screen.findAllByRole('listitem')).length).toBeLessThanOrEqual(80);
    expect(await screen.findByText('Activity 0')).toBeInTheDocument();
    expect(screen.queryByText('Activity 9999')).not.toBeInTheDocument();
  });
});
