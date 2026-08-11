import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import PiContextStatus from '../agent/components/PiContextStatus';
import PiSessionTimeline from '../agent/components/PiSessionTimeline';
import PiSessionTree, { type PiSessionTreeNode } from '../agent/components/PiSessionTree';

function renderTimeline(extra: Partial<Parameters<typeof PiSessionTimeline>[0]> = {}) {
  const props: Parameters<typeof PiSessionTimeline>[0] = {
    entries: [],
    onSteer: () => undefined,
    onFollowUp: () => undefined,
    onCancel: () => undefined,
    ...extra,
  };
  return { props, ...render(<PiSessionTimeline {...props} />) };
}

describe('Pi steering and follow-up queues', () => {
  it('shows queued steering and queued follow-up as separate groups', () => {
    renderTimeline({
      queuedSteering: [{ id: 's-1', text: '优先修复样式' }],
      queuedFollowUps: [{ id: 'f-1', text: '完成后总结变更' }],
    });
    const steeringGroup = screen.getByText('已排队引导').closest('[data-queue-group]');
    const followUpGroup = screen.getByText('已排队追问').closest('[data-queue-group]');
    expect(steeringGroup).toHaveAttribute('data-queue-group', 'steering');
    expect(followUpGroup).toHaveAttribute('data-queue-group', 'follow_up');
    expect(steeringGroup!.textContent).toContain('优先修复样式');
    expect(steeringGroup!.textContent).not.toContain('完成后总结变更');
    expect(followUpGroup!.textContent).toContain('完成后总结变更');
  });

  it('keeps command-facing keys from the composition layer instead of rebuilding them', () => {
    const { rerender } = render(
      <PiSessionTimeline entries={[]} queuedSteering={[{ id: 'stable-key-1', text: '继续' }]} />,
    );
    const before = screen.getByText('继续').closest('[data-queue-id]')!.getAttribute('data-queue-id');
    rerender(<PiSessionTimeline entries={[]} queuedSteering={[{ id: 'stable-key-1', text: '继续' }]} />);
    const after = screen.getByText('继续').closest('[data-queue-id]')!.getAttribute('data-queue-id');
    expect(before).toBe('stable-key-1');
    expect(after).toBe('stable-key-1');
  });

  it('does not present queued items as settled while a resync is in flight', () => {
    renderTimeline({ queuedSteering: [{ id: 's-1', text: '继续' }], queueSyncing: true });
    expect(screen.getByText(/队列同步中/)).toBeInTheDocument();
    expect(screen.queryByText(/已完成/)).not.toBeInTheDocument();
  });
});

describe('Pi steering composer', () => {
  it('submits steering text through the callback', () => {
    const onSteer = vi.fn();
    renderTimeline({ onSteer });
    fireEvent.change(screen.getByRole('textbox', { name: '插入引导或追问' }), {
      target: { value: '先跑测试' },
    });
    fireEvent.click(screen.getByRole('button', { name: /发\s*送/ }));
    expect(onSteer).toHaveBeenCalledTimes(1);
    expect(onSteer).toHaveBeenCalledWith('先跑测试');
  });

  it('switches to follow-up mode and submits through the follow-up callback', () => {
    const onSteer = vi.fn();
    const onFollowUp = vi.fn();
    renderTimeline({ onSteer, onFollowUp });
    fireEvent.click(screen.getByText('追加追问'));
    fireEvent.change(screen.getByRole('textbox', { name: '插入引导或追问' }), {
      target: { value: '补充边界条件' },
    });
    fireEvent.click(screen.getByRole('button', { name: /发\s*送/ }));
    expect(onFollowUp).toHaveBeenCalledTimes(1);
    expect(onFollowUp).toHaveBeenCalledWith('补充边界条件');
    expect(onSteer).not.toHaveBeenCalled();
  });

  it('clears the input after a successful submit', () => {
    renderTimeline({});
    const input = screen.getByRole('textbox', { name: '插入引导或追问' }) as HTMLInputElement;
    fireEvent.change(input, { target: { value: '继续' } });
    fireEvent.click(screen.getByRole('button', { name: /发\s*送/ }));
    expect(input.value).toBe('');
  });

  it('never submits blank or whitespace-only input', () => {
    const onSteer = vi.fn();
    renderTimeline({ onSteer });
    const input = screen.getByRole('textbox', { name: '插入引导或追问' });
    fireEvent.change(input, { target: { value: '   ' } });
    fireEvent.click(screen.getByRole('button', { name: /发\s*送/ }));
    fireEvent.change(input, { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: /发\s*送/ }));
    expect(onSteer).not.toHaveBeenCalled();
  });

  it('blocks duplicate submits while a command is busy', () => {
    const onSteer = vi.fn();
    renderTimeline({ onSteer, commandBusy: { steer: true } });
    const input = screen.getByRole('textbox', { name: '插入引导或追问' });
    fireEvent.change(input, { target: { value: '继续' } });
    const submit = screen.getByRole('button', { name: /发\s*送/ });
    expect(submit).toBeDisabled();
    fireEvent.click(submit);
    expect(onSteer).not.toHaveBeenCalled();
  });

  it('emits cancel through the callback and blocks it while busy', () => {
    const onCancel = vi.fn();
    const { rerender, props } = renderTimeline({ onCancel });
    fireEvent.click(screen.getByRole('button', { name: '停止当前任务' }));
    expect(onCancel).toHaveBeenCalledTimes(1);

    rerender(<PiSessionTimeline {...props} commandBusy={{ cancel: true }} />);
    expect(screen.getByRole('button', { name: '停止当前任务' })).toBeDisabled();
  });

  it('disables inapplicable commands in a terminal session', () => {
    renderTimeline({
      commandsDisabled: true,
      terminal: { status: 'failed', reasonLabel: '执行失败' },
    });
    expect(screen.getByRole('textbox', { name: '插入引导或追问' })).toBeDisabled();
    expect(screen.getByRole('button', { name: /发\s*送/ })).toBeDisabled();
    expect(screen.getByRole('button', { name: '停止当前任务' })).toBeDisabled();
  });
});

describe('Pi branch and compaction callbacks', () => {
  it('emits branch with the server node id through the tree callback', () => {
    const onBranch = vi.fn();
    const nodes: PiSessionTreeNode[] = [
      { id: 'root', parentId: null, label: '主会话', kind: 'session', navigable: false },
      { id: 'branch-1', parentId: 'root', label: '分支一', kind: 'branch', navigable: true },
    ];
    render(<PiSessionTree nodes={nodes} currentNodeId="root" onBranch={onBranch} />);
    fireEvent.click(screen.getByRole('button', { name: '从 分支一 创建分支' }));
    expect(onBranch).toHaveBeenCalledTimes(1);
    expect(onBranch).toHaveBeenCalledWith('branch-1', undefined);
  });

  it('emits compaction through the context status callback', () => {
    const onCompact = vi.fn();
    render(
      <PiContextStatus
        freshness="authoritative"
        compaction={{ count: 1, lastLabel: '已完成 1 次压缩' }}
        onCompact={onCompact}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: '压缩上下文' }));
    expect(onCompact).toHaveBeenCalledTimes(1);
  });
});
