import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import PiConnectionRecovery from '../agent/components/PiConnectionRecovery';
import PiContextStatus from '../agent/components/PiContextStatus';
import PiSessionTimeline, { type PiTimelineEntry } from '../agent/components/PiSessionTimeline';
import PiSessionTree, { type PiSessionTreeNode } from '../agent/components/PiSessionTree';

function entry(partial: Partial<PiTimelineEntry> & Pick<PiTimelineEntry, 'id'>): PiTimelineEntry {
  return {
    kind: 'unknown',
    status: 'unknown',
    title: '会话事件',
    ...partial,
  };
}

describe('PiSessionTimeline', () => {
  it('renders entries in the given server order with stable data-entry-id keys', () => {
    render(
      <PiSessionTimeline
        entries={[
          entry({ id: 'evt-7', kind: 'prompt', status: 'completed', title: '提交任务', detail: '修复登录页样式' }),
          entry({ id: 'evt-3', kind: 'tool', status: 'running', title: 'read_file' }),
          entry({ id: 'evt-9', kind: 'mutation', status: 'completed', title: '更新 2 个文件' }),
        ]}
      />,
    );
    const list = screen.getByRole('list', { name: '会话事件' });
    const items = Array.from(list.querySelectorAll('[data-entry-id]'));
    // 不重排：保持传入顺序（服务端顺序），即使 sequence 看起来乱序也不自行排序
    expect(items.map((item) => item.getAttribute('data-entry-id'))).toEqual(['evt-7', 'evt-3', 'evt-9']);
  });

  it('deduplicates replayed entries by id so duplicates never produce two UI rows', () => {
    render(
      <PiSessionTimeline
        entries={[
          entry({ id: 'evt-1', kind: 'prompt', status: 'completed', title: '提交任务' }),
          entry({ id: 'evt-1', kind: 'prompt', status: 'completed', title: '提交任务' }),
        ]}
      />,
    );
    expect(screen.getAllByText('提交任务')).toHaveLength(1);
  });

  it('shows a safe generic label for unknown event kinds and never dumps raw payloads', () => {
    const hostile = {
      id: 'evt-x',
      kind: 'unknown',
      status: 'unknown',
      title: 'session.updated',
      detail: 'public summary',
      // 组合层可能透传的未知字段，组件不得渲染
      hidden_reasoning: 'chain-of-thought-must-not-leak',
      payload: { ticket: 'secret-ticket-value' },
    } as unknown as PiTimelineEntry;
    const { container } = render(<PiSessionTimeline entries={[hostile]} />);
    expect(screen.getByText('session.updated')).toBeInTheDocument();
    expect(container.textContent).not.toContain('chain-of-thought-must-not-leak');
    expect(container.textContent).not.toContain('secret-ticket-value');
    expect(container.textContent).not.toContain('"payload"');
  });

  it('renders an explicit empty state when no entries exist', () => {
    render(<PiSessionTimeline entries={[]} />);
    expect(screen.getByText(/暂无会话事件/)).toBeInTheDocument();
  });

  it('bounds long lists and reports how many earlier events were collapsed', () => {
    const entries = Array.from({ length: 250 }, (_, index) =>
      entry({ id: `evt-${index}`, kind: 'turn_progress', status: 'completed', title: `进度 ${index}` }),
    );
    render(<PiSessionTimeline entries={entries} maxEntries={200} />);
    expect(screen.getAllByRole('listitem')).toHaveLength(200);
    expect(screen.getByText(/已折叠 50 条较早事件/)).toBeInTheDocument();
  });

  it('clamps over-long detail text instead of expanding large payloads', () => {
    const detail = 'x'.repeat(2_000);
    render(
      <PiSessionTimeline
        entries={[entry({ id: 'evt-long', kind: 'mutation', status: 'completed', title: '文件变更', detail })]}
      />,
    );
    const node = screen.getByTestId('timeline-detail-evt-long');
    expect(node.textContent!.length).toBeLessThanOrEqual(481);
    expect(node.textContent!.endsWith('…')).toBe(true);
  });

  it('shows a terminal banner and no action affordances for a finished session', () => {
    render(
      <PiSessionTimeline
        entries={[entry({ id: 'evt-1', kind: 'prompt', status: 'completed', title: '提交任务' })]}
        terminal={{ status: 'completed', reasonLabel: '任务已完成' }}
        commandsDisabled
        onSteer={() => undefined}
        onCancel={() => undefined}
      />,
    );
    expect(screen.getByRole('status').textContent).toContain('会话已完成');
    expect(screen.queryByRole('button', { name: /批\s*准/ })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /发\s*送/ })).toBeDisabled();
    expect(screen.getByRole('button', { name: /停止当前任务/ })).toBeDisabled();
  });

  it('renders the actual terminal outcome instead of a generic success state', () => {
    render(<PiSessionTimeline entries={[]} terminal={{ status: 'failed' }} />);
    expect(screen.getByRole('status')).toHaveTextContent(/失败/);
  });

  it('disables commands directly from terminal state without a second caller flag', () => {
    render(
      <PiSessionTimeline
        entries={[]}
        terminal={{ status: 'cancelled' }}
        onSteer={() => undefined}
        onCancel={() => undefined}
      />,
    );
    expect(screen.getByRole('button', { name: /发\s*送/ })).toBeDisabled();
    expect(screen.getByRole('button', { name: /停止当前任务/ })).toBeDisabled();
  });

  it('shows queued steering and follow-up separately with their stable ids', () => {
    render(
      <PiSessionTimeline
        entries={[]}
        queuedSteering={[{ id: 'queue-s-1', text: '先处理样式问题' }]}
        queuedFollowUps={[{ id: 'queue-f-1', text: '之后补一份说明' }]}
      />,
    );
    expect(screen.getByText('已排队引导')).toBeInTheDocument();
    expect(screen.getByText('已排队追问')).toBeInTheDocument();
    expect(screen.getByText('先处理样式问题').closest('[data-queue-id]')).toHaveAttribute('data-queue-id', 'queue-s-1');
    expect(screen.getByText('之后补一份说明').closest('[data-queue-id]')).toHaveAttribute('data-queue-id', 'queue-f-1');
  });

  it('marks the queue as syncing during resync instead of presenting it as settled', () => {
    render(
      <PiSessionTimeline
        entries={[]}
        queuedSteering={[{ id: 'queue-s-1', text: '继续' }]}
        queueSyncing
      />,
    );
    expect(screen.getByText(/队列同步中/)).toBeInTheDocument();
    expect(screen.queryByText(/已完成/)).not.toBeInTheDocument();
  });
});

describe('PiContextStatus', () => {
  it('labels an authoritative projection clearly', () => {
    render(<PiContextStatus freshness="authoritative" goal={{ title: '修复登录页' }} />);
    expect(screen.getByText('权威快照')).toBeInTheDocument();
    expect(screen.getByText('修复登录页')).toBeInTheDocument();
  });

  it('labels resyncing and stale projections distinctly', () => {
    const { rerender } = render(<PiContextStatus freshness="resyncing" />);
    expect(screen.getByText('重新同步中')).toBeInTheDocument();
    rerender(<PiContextStatus freshness="stale" />);
    expect(screen.getByText('状态待恢复')).toBeInTheDocument();
  });

  it('shows unknown instead of fabricating zero when usage numbers are missing', () => {
    render(<PiContextStatus freshness="authoritative" contextUsage={{ usedTokens: null, limitTokens: null }} />);
    expect(screen.getAllByText('未知').length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText(/0\s*\/\s*0/)).not.toBeInTheDocument();
  });

  it('warns when context usage approaches the limit', () => {
    render(
      <PiContextStatus
        freshness="authoritative"
        contextUsage={{ usedTokens: 9_000, limitTokens: 10_000 }}
      />,
    );
    expect(screen.getByText('接近上下文上限')).toBeInTheDocument();
  });

  it('exposes compaction through a callback prop with busy and disabled states', () => {
    const onCompact = vi.fn();
    const { rerender } = render(
      <PiContextStatus freshness="authoritative" compaction={{ count: 2 }} onCompact={onCompact} />,
    );
    fireEvent.click(screen.getByRole('button', { name: '压缩上下文' }));
    expect(onCompact).toHaveBeenCalledTimes(1);

    rerender(
      <PiContextStatus freshness="authoritative" compaction={{ count: 2 }} onCompact={onCompact} compactBusy />,
    );
    const busyButton = screen.getByRole('button', { name: '压缩上下文' });
    expect(busyButton).toBeDisabled();
    expect(busyButton).toHaveAttribute('aria-busy', 'true');

    rerender(
      <PiContextStatus freshness="authoritative" compaction={{ count: 2 }} onCompact={onCompact} compactDisabled />,
    );
    expect(screen.getByRole('button', { name: '压缩上下文' })).toBeDisabled();
  });

  it('renders provenance without private absolute paths or secrets', () => {
    const { container } = render(
      <PiContextStatus
        freshness="authoritative"
        provenance={{ workspaceLabel: 'demo-workspace', resources: ['AGENTS.md'], skills: ['code-review'] }}
      />,
    );
    expect(screen.getByText('demo-workspace')).toBeInTheDocument();
    expect(screen.getByText('code-review')).toBeInTheDocument();
    expect(container.textContent).not.toMatch(/runtime_token|ticket/i);
  });
});

describe('PiSessionTree', () => {
  const nodes: PiSessionTreeNode[] = [
    { id: 'node-root', parentId: null, label: '主会话', kind: 'session', navigable: false },
    { id: 'node-a', parentId: 'node-root', label: '分支 A', kind: 'branch', summary: '样式修复', navigable: true },
    { id: 'node-b', parentId: 'node-a', label: '压缩节点', kind: 'compaction', summary: '上下文压缩', navigable: true },
  ];

  it('marks the current node with aria-current and lists nodes by stable id', () => {
    render(<PiSessionTree nodes={nodes} currentNodeId="node-a" />);
    const tree = screen.getByRole('list', { name: '会话分支树' });
    const items = Array.from(tree.querySelectorAll('[data-node-id]'));
    expect(items.map((item) => item.getAttribute('data-node-id'))).toEqual(['node-root', 'node-a', 'node-b']);
    const current = tree.querySelector('[data-node-id="node-a"]');
    expect(current).toHaveAttribute('aria-current', 'true');
    expect(tree.querySelector('[data-node-id="node-root"]')).not.toHaveAttribute('aria-current');
  });

  it('is keyboard operable and emits branch through the callback prop', async () => {
    const user = userEvent.setup();
    const onBranch = vi.fn();
    render(<PiSessionTree nodes={nodes} currentNodeId="node-a" onBranch={onBranch} />);
    const branchButton = screen.getByRole('button', { name: '从 分支 A 创建分支' });
    branchButton.focus();
    await user.keyboard('{Enter}');
    expect(onBranch).toHaveBeenCalledTimes(1);
    expect(onBranch).toHaveBeenCalledWith('node-a', undefined);
  });

  it('never renders a branch affordance for non-navigable nodes', () => {
    render(<PiSessionTree nodes={nodes} currentNodeId="node-root" onBranch={() => undefined} />);
    expect(screen.queryByRole('button', { name: /从 主会话 创建分支/ })).not.toBeInTheDocument();
    expect(screen.getByText('不可导航')).toBeInTheDocument();
  });

  it('clamps depth beyond maxDepth instead of rendering unbounded nesting', () => {
    const deep: PiSessionTreeNode[] = [{ id: 'n0', parentId: null, label: 'n0', kind: 'session', navigable: true }];
    for (let index = 1; index < 10; index += 1) {
      deep.push({ id: `n${index}`, parentId: `n${index - 1}`, label: `n${index}`, kind: 'branch', navigable: true });
    }
    render(<PiSessionTree nodes={deep} currentNodeId="n9" maxDepth={3} />);
    const tree = screen.getByRole('list', { name: '会话分支树' });
    const depths = Array.from(tree.querySelectorAll('[data-depth]')).map((item) =>
      Number(item.getAttribute('data-depth')),
    );
    expect(Math.max(...depths)).toBe(3);
    expect(screen.getAllByText('深度受限').length).toBeGreaterThanOrEqual(1);
  });

  it('degrades safely for an unknown parent and for an empty tree', () => {
    const orphan: PiSessionTreeNode[] = [
      { id: 'orphan', parentId: 'missing-parent', label: '孤儿节点', kind: 'unknown', navigable: true },
    ];
    const { rerender } = render(<PiSessionTree nodes={orphan} currentNodeId={null} />);
    const orphanNode = document.querySelector('[data-node-id="orphan"]');
    expect(orphanNode).toHaveAttribute('data-depth', '0');
    expect(screen.getByText('父节点未知')).toBeInTheDocument();

    rerender(<PiSessionTree nodes={[]} currentNodeId={null} />);
    expect(screen.getByText(/暂无会话节点/)).toBeInTheDocument();
  });

  it('keeps the restored current node selected after recovery', () => {
    const { rerender } = render(<PiSessionTree nodes={nodes} currentNodeId="node-a" />);
    rerender(<PiSessionTree nodes={nodes} currentNodeId="node-b" />);
    const tree = screen.getByRole('list', { name: '会话分支树' });
    expect(tree.querySelector('[data-node-id="node-b"]')).toHaveAttribute('aria-current', 'true');
  });

  it('disables the busy branch action without disabling the whole tree', () => {
    render(
      <PiSessionTree nodes={nodes} currentNodeId="node-a" onBranch={() => undefined} branchBusyId="node-a" />,
    );
    expect(screen.getByRole('button', { name: '从 分支 A 创建分支' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '从 压缩节点 创建分支' })).toBeEnabled();
  });
});

describe('PiConnectionRecovery', () => {
  it('announces connection state in a polite live region', () => {
    render(<PiConnectionRecovery phase="connecting" />);
    const status = screen.getByRole('status');
    expect(status).toHaveAttribute('aria-live', 'polite');
    expect(status.textContent).toContain('正在连接');
  });

  it('shows reconnect attempt and next backoff hint without raw errors', () => {
    render(
      <PiConnectionRecovery phase="reconnecting" attempt={2} nextRetryDelayMs={500} reason="gap" />,
    );
    const status = screen.getByRole('status');
    expect(status.textContent).toContain('第 2 次');
    expect(status.textContent).toContain('约 1 秒后重试');
    expect(status.textContent).toContain('事件流出现间隙');
  });

  it('uses a generic ticket message and never leaks ticket or token material', () => {
    const { container } = render(
      <PiConnectionRecovery phase="recoverable" reason="ticket_unavailable" onRetry={() => undefined} />,
    );
    expect(container.textContent).toContain('连接凭据暂不可用');
    expect(container.textContent).not.toMatch(/ticket=|runtime_token|bearer/i);
  });

  it('never presents a terminal session as reconnectable', () => {
    render(
      <PiConnectionRecovery
        phase="terminal"
        reason={null}
        onRetry={() => undefined}
        onResync={() => undefined}
        onStop={() => undefined}
      />,
    );
    expect(screen.getByRole('status').textContent).toContain('会话已结束');
    expect(screen.queryByRole('button', { name: '重试连接' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '重新同步' })).not.toBeInTheDocument();
  });

  it('exposes retry/resync/stop through callbacks and blocks repeats while busy', () => {
    const onRetry = vi.fn();
    const onResync = vi.fn();
    const onStop = vi.fn();
    const { rerender } = render(
      <PiConnectionRecovery phase="recoverable" reason="digest_mismatch" onRetry={onRetry} onResync={onResync} onStop={onStop} />,
    );
    fireEvent.click(screen.getByRole('button', { name: '重试连接' }));
    fireEvent.click(screen.getByRole('button', { name: '重新同步' }));
    fireEvent.click(screen.getByRole('button', { name: /停\s*止/ }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(onResync).toHaveBeenCalledTimes(1);
    expect(onStop).toHaveBeenCalledTimes(1);

    rerender(
      <PiConnectionRecovery phase="recoverable" reason="digest_mismatch" busy onRetry={onRetry} onResync={onResync} onStop={onStop} />,
    );
    for (const name of ['重试连接', '重新同步', /停\s*止/]) {
      expect(screen.getByRole('button', { name })).toBeDisabled();
    }
  });
});

describe('Pi workbench components do not touch transports or legacy stores', () => {
  it('never constructs WebSocket/EventSource or issues REST calls while rendering', () => {
    const webSocketSpy = vi.fn();
    const eventSourceSpy = vi.fn();
    const fetchSpy = vi.fn();
    vi.stubGlobal('WebSocket', webSocketSpy);
    vi.stubGlobal('EventSource', eventSourceSpy);
    vi.stubGlobal('fetch', fetchSpy);
    try {
      render(
        <>
          <PiSessionTimeline entries={[entry({ id: 'e1', title: 'x' })]} />
          <PiContextStatus freshness="authoritative" />
          <PiSessionTree nodes={[]} currentNodeId={null} />
          <PiConnectionRecovery phase="connected" />
        </>,
      );
      expect(webSocketSpy).not.toHaveBeenCalled();
      expect(eventSourceSpy).not.toHaveBeenCalled();
      expect(fetchSpy).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('does not persist any state into web storage', () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    try {
      render(
        <PiSessionTimeline
          entries={[entry({ id: 'e1', kind: 'steering', status: 'pending', title: '引导' })]}
          queuedSteering={[{ id: 'q1', text: '继续' }]}
          onSteer={() => undefined}
        />,
      );
      fireEvent.click(screen.getByRole('button', { name: /发\s*送/ }));
      expect(setItem).not.toHaveBeenCalled();
    } finally {
      setItem.mockRestore();
    }
  });
});
