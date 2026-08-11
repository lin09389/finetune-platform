import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import PiSessionTimeline, { type PiTimelineEntry } from '../agent/components/PiSessionTimeline';

function approvalEntry(partial: Partial<PiTimelineEntry>): PiTimelineEntry {
  return {
    id: 'part-1',
    approvalPartId: 'part-1',
    kind: 'approval',
    status: 'pending',
    title: '写入 src/login.tsx 前需要确认',
    ...partial,
  };
}

describe('Pi approval presentation', () => {
  it('renders a pending approval with approve and reject affordances', () => {
    render(<PiSessionTimeline entries={[approvalEntry({})]} onApprove={() => undefined} />);
    expect(screen.getByText('写入 src/login.tsx 前需要确认')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /批\s*准/ })).toBeEnabled();
    expect(screen.getByRole('button', { name: /拒\s*绝/ })).toBeEnabled();
  });

  it('emits approve and reject with the server part id and a boolean decision', () => {
    const onApprove = vi.fn();
    render(<PiSessionTimeline entries={[approvalEntry({})]} onApprove={onApprove} />);
    fireEvent.click(screen.getByRole('button', { name: /批\s*准/ }));
    expect(onApprove).toHaveBeenCalledTimes(1);
    expect(onApprove).toHaveBeenCalledWith('part-1', true);
  });

  it('keeps the timeline row identity separate from the approval part id', () => {
    const onApprove = vi.fn();
    render(
      <PiSessionTimeline
        entries={[approvalEntry({ id: 'event-sequence-42', approvalPartId: 'part-9' })]}
        onApprove={onApprove}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /批\s*准/ }));
    expect(onApprove).toHaveBeenCalledWith('part-9', true);
  });

  it('emits a rejection decision exactly once', () => {
    const onApprove = vi.fn();
    render(<PiSessionTimeline entries={[approvalEntry({})]} onApprove={onApprove} />);
    fireEvent.click(screen.getByRole('button', { name: /拒\s*绝/ }));
    expect(onApprove).toHaveBeenCalledTimes(1);
    expect(onApprove).toHaveBeenCalledWith('part-1', false);
  });

  it('locks the decision locally so a pending entry cannot be submitted twice', () => {
    const onApprove = vi.fn();
    render(<PiSessionTimeline entries={[approvalEntry({})]} onApprove={onApprove} />);
    fireEvent.click(screen.getByRole('button', { name: /批\s*准/ }));
    expect(screen.queryByRole('button', { name: /批\s*准/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /拒\s*绝/ })).not.toBeInTheDocument();
    expect(screen.getByText(/已提交审批决定/)).toBeInTheDocument();
    expect(onApprove).toHaveBeenCalledTimes(1);
  });

  it('keeps approval actions available when command submission throws', () => {
    const onApprove = vi.fn(() => {
      throw new Error('controller rejected command');
    });
    render(<PiSessionTimeline entries={[approvalEntry({})]} onApprove={onApprove} />);

    fireEvent.click(screen.getByRole('button', { name: /批\s*准/ }));

    expect(screen.queryByText(/已提交审批决定/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /批\s*准/ })).toBeEnabled();
    expect(screen.getByRole('button', { name: /拒\s*绝/ })).toBeEnabled();
  });

  it('disables approval actions while busy so a submit cannot repeat', () => {
    const onApprove = vi.fn();
    render(<PiSessionTimeline entries={[approvalEntry({})]} onApprove={onApprove} approvalBusy />);
    expect(screen.getByRole('button', { name: /批\s*准/ })).toBeDisabled();
    expect(screen.getByRole('button', { name: /拒\s*绝/ })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: /批\s*准/ }));
    expect(onApprove).not.toHaveBeenCalled();
  });

  it('does not show a handled approval as pending again', () => {
    render(
      <PiSessionTimeline
        entries={[approvalEntry({ status: 'completed', badge: '已批准' })]}
        onApprove={() => undefined}
      />,
    );
    expect(screen.queryByRole('button', { name: /批\s*准/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /拒\s*绝/ })).not.toBeInTheDocument();
    expect(screen.getByText('已批准')).toBeInTheDocument();
  });

  it('renders a replayed duplicate receipt/entry only once', () => {
    render(
      <PiSessionTimeline
        entries={[approvalEntry({}), approvalEntry({})]}
        onApprove={() => undefined}
      />,
    );
    expect(screen.getAllByRole('button', { name: /批\s*准/ })).toHaveLength(1);
    expect(screen.getAllByText('写入 src/login.tsx 前需要确认')).toHaveLength(1);
  });

  it('fails closed when approval status is unknown or drifted', () => {
    render(
      <PiSessionTimeline
        entries={[approvalEntry({ status: 'unknown', title: '' })]}
        onApprove={() => undefined}
      />,
    );
    expect(screen.getByText(/审批状态未知/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /批\s*准/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /拒\s*绝/ })).not.toBeInTheDocument();
  });

  it('fails closed when a pending approval has no protocol part id', () => {
    render(
      <PiSessionTimeline
        entries={[approvalEntry({ approvalPartId: undefined })]}
        onApprove={() => undefined}
      />,
    );
    expect(screen.getByText(/审批目标缺失/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /批\s*准/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /拒\s*绝/ })).not.toBeInTheDocument();
  });

  it('uses a generic title when approval detail is missing', () => {
    render(<PiSessionTimeline entries={[approvalEntry({ title: '' })]} onApprove={() => undefined} />);
    expect(screen.getByText('等待审批')).toBeInTheDocument();
  });

  it('does not read approval state from any legacy SSE store or transport', () => {
    const eventSourceSpy = vi.fn();
    const fetchSpy = vi.fn();
    vi.stubGlobal('EventSource', eventSourceSpy);
    vi.stubGlobal('fetch', fetchSpy);
    try {
      render(<PiSessionTimeline entries={[approvalEntry({})]} onApprove={() => undefined} />);
      expect(eventSourceSpy).not.toHaveBeenCalled();
      expect(fetchSpy).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
