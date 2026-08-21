import {
  CheckCircleOutlined,
  CodeOutlined,
  FileTextOutlined,
  FolderOpenOutlined,
  GitlabOutlined,
  LoadingOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  PlusOutlined,
  ReloadOutlined,
  SearchOutlined,
  SendOutlined,
  StopOutlined,
} from '@ant-design/icons';
import { Button, Input, Tooltip, type InputRef } from 'antd';
import type { CSSProperties, KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent, ReactNode } from 'react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Virtuoso, type VirtuosoHandle } from 'react-virtuoso';
import AgentMarkdownRenderer from '../components/AgentMarkdownRenderer';
import type { PiWorkbenchPendingApproval, PiWorkbenchTimelineItem } from '../protocol/piClientProtocol';
import type { RecentAgentSession } from '../runtime/agentRuntime';
import {
  getAgentClientGitSnapshot,
  getAgentClientTimeline,
  resolveAgentClientGitAction,
  runAgentClientGitAction,
  type AgentClientGitAction,
  type AgentClientGitSnapshot,
} from '../../services/api';
import { buildCodingFeed, mergeTimelineEvents } from './codingWorkbenchViewModel';
import styles from './PiAgentWorkbench.module.css';

type DockTab = 'overview' | 'changes' | 'terminal' | 'approval';

export interface CodingWorkbenchShellProps {
  sessionId: string | null;
  sessions: readonly RecentAgentSession[];
  events: readonly PiWorkbenchTimelineItem[];
  status: string;
  connectionLabel: string;
  pendingApproval: PiWorkbenchPendingApproval | null;
  draft: string;
  disabled: boolean;
  workspaceChooser?: ReactNode;
  notices?: ReactNode;
  connectionRecovery?: ReactNode;
  auxiliaryStatus?: ReactNode;
  enableExternalReads?: boolean;
  onDraftChange: (value: string) => void;
  onSubmit: () => void;
  onCancel: () => void;
  onApprove: (partId: string, approved: boolean) => void;
  onSelectSession?: (sessionId: string) => void;
  onNewSession?: () => void;
  onUpdateSession?: (sessionId: string, update: {
    display_title?: string | null; pinned?: boolean; archived?: boolean;
  }) => void;
}

type LayoutPreference = {
  railCollapsed: boolean;
  dockCollapsed: boolean;
  railWidth: number;
  dockWidth: number;
};

const LAYOUT_KEY = 'finetune.agent-coding-workbench.layout.v1';
const DEFAULT_LAYOUT: LayoutPreference = {
  railCollapsed: false, dockCollapsed: false, railWidth: 268, dockWidth: 390,
};

function readLayoutPreference(): LayoutPreference {
  try {
    const value = JSON.parse(window.localStorage.getItem(LAYOUT_KEY) || '{}') as Partial<LayoutPreference>;
    return {
      railCollapsed: Boolean(value.railCollapsed),
      dockCollapsed: Boolean(value.dockCollapsed),
      railWidth: Math.min(380, Math.max(210, Number(value.railWidth) || DEFAULT_LAYOUT.railWidth)),
      dockWidth: Math.min(620, Math.max(300, Number(value.dockWidth) || DEFAULT_LAYOUT.dockWidth)),
    };
  } catch {
    return DEFAULT_LAYOUT;
  }
}

function sessionTitle(session: RecentAgentSession): string {
  return session.displayTitle || session.title || 'Untitled task';
}

function stateLabel(status: string): string {
  const labels: Record<string, string> = {
    idle: 'Ready', running: 'Working', waiting_permission: 'Approval needed',
    waiting_approval: 'Approval needed', verifying: 'Verifying', repairing: 'Repairing',
    completed: 'Completed', failed: 'Failed', interrupted: 'Stopped', needs_manual_review: 'Review needed',
  };
  return labels[status] || status;
}

export default function CodingWorkbenchShell({
  sessionId,
  sessions,
  events,
  status,
  connectionLabel,
  pendingApproval,
  draft,
  disabled,
  workspaceChooser,
  notices,
  connectionRecovery,
  auxiliaryStatus,
  enableExternalReads = false,
  onDraftChange,
  onSubmit,
  onCancel,
  onApprove,
  onSelectSession,
  onNewSession,
  onUpdateSession,
}: CodingWorkbenchShellProps) {
  const [layout, setLayout] = useState(readLayoutPreference);
  const { railCollapsed, dockCollapsed, railWidth, dockWidth } = layout;
  const [dockTab, setDockTab] = useState<DockTab>('overview');
  const [search, setSearch] = useState('');
  const [showArchived, setShowArchived] = useState(false);
  const [editingSessionId, setEditingSessionId] = useState<string | null>(null);
  const [editingTitle, setEditingTitle] = useState('');
  const [history, setHistory] = useState<PiWorkbenchTimelineItem[]>([]);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyHasMore, setHistoryHasMore] = useState(false);
  const [git, setGit] = useState<AgentClientGitSnapshot | null>(null);
  const [gitError, setGitError] = useState<string | null>(null);
  const [gitLoading, setGitLoading] = useState(false);
  const [gitActionError, setGitActionError] = useState<string | null>(null);
  const [commitMessage, setCommitMessage] = useState('');
  const [branchName, setBranchName] = useState('');
  const [lastRecoveryId, setLastRecoveryId] = useState<string | null>(null);
  const [showNewContent, setShowNewContent] = useState(false);
  const feedRef = useRef<VirtuosoHandle>(null);
  const composerRef = useRef<InputRef>(null);
  const followBottom = useRef(true);
  const dockSelectionPinned = useRef(false);
  const initiallyPositionedSession = useRef<string | null>(null);

  useEffect(() => {
    window.localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout));
  }, [layout]);

  useEffect(() => {
    if (!disabled) composerRef.current?.focus();
  }, [disabled, sessionId]);

  const resizePanel = useCallback((panel: 'rail' | 'dock', event: ReactPointerEvent<HTMLDivElement>) => {
    event.currentTarget.setPointerCapture(event.pointerId);
    const startX = event.clientX;
    const startWidth = panel === 'rail' ? railWidth : dockWidth;
    const onMove = (move: PointerEvent) => {
      const delta = panel === 'rail' ? move.clientX - startX : startX - move.clientX;
      setLayout((current) => ({
        ...current,
        [panel === 'rail' ? 'railWidth' : 'dockWidth']:
          Math.min(panel === 'rail' ? 380 : 620, Math.max(panel === 'rail' ? 210 : 300, startWidth + delta)),
      }));
    };
    const onUp = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp, { once: true });
  }, [dockWidth, railWidth]);

  const resizeWithKeyboard = (panel: 'rail' | 'dock', event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    const direction = event.key === 'ArrowRight' ? 1 : -1;
    setLayout((current) => ({
      ...current,
      [panel === 'rail' ? 'railWidth' : 'dockWidth']: Math.min(
        panel === 'rail' ? 380 : 620,
        Math.max(
          panel === 'rail' ? 210 : 300,
          current[panel === 'rail' ? 'railWidth' : 'dockWidth'] + direction * (panel === 'rail' ? 12 : -12),
        ),
      ),
    }));
  };

  useEffect(() => {
    setHistory([]);
    setHistoryHasMore(false);
  }, [sessionId]);

  const combinedEvents = useMemo(() => mergeTimelineEvents(history, events), [events, history]);
  const feed = useMemo(() => buildCodingFeed(combinedEvents), [combinedEvents]);
  const commands = useMemo(() => feed.filter((item) => item.kind === 'command'), [feed]);
  const plan = useMemo(() => [...feed].reverse().find((item) => item.kind === 'plan'), [feed]);
  const lastFeedItem = feed[feed.length - 1];
  const lastFeedText = lastFeedItem?.kind === 'message' ? lastFeedItem.text : '';
  const gitApproval = git?.pending_actions?.[0] || null;

  useEffect(() => {
    if (!feed.length) return undefined;
    const feedSession = sessionId ?? '__new-session__';
    if (initiallyPositionedSession.current === feedSession) return undefined;
    initiallyPositionedSession.current = feedSession;
    const frame = window.requestAnimationFrame(() => {
      feedRef.current?.scrollToIndex({ index: feed.length - 1, align: 'end', behavior: 'auto' });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [feed.length, sessionId]);

  const loadOlder = useCallback(async () => {
    if (!enableExternalReads || !sessionId || historyLoading) return;
    const before = combinedEvents[0]?.sequence ?? null;
    if (before === 0) return;
    setHistoryLoading(true);
    try {
      const page = await getAgentClientTimeline(sessionId, before, 50);
      setHistory((current) => mergeTimelineEvents(page.items, current));
      setHistoryHasMore(page.has_more);
    } finally {
      setHistoryLoading(false);
    }
  }, [combinedEvents, enableExternalReads, historyLoading, sessionId]);

  useEffect(() => {
    if (enableExternalReads && sessionId && events[0]?.sequence && history.length === 0) void loadOlder();
  }, [enableExternalReads, events, history.length, loadOlder, sessionId]);

  const refreshGit = useCallback(async () => {
    if (!enableExternalReads || !sessionId) return;
    setGitLoading(true);
    try {
      setGit(await getAgentClientGitSnapshot(sessionId));
      setGitError(null);
    } catch {
      setGitError('Git review is unavailable for this task.');
    } finally {
      setGitLoading(false);
    }
  }, [enableExternalReads, sessionId]);

  useEffect(() => {
    if (!enableExternalReads || !sessionId) {
      setGit(null);
      setGitError(null);
      return undefined;
    }
    void refreshGit();
    const onFocus = () => { if (!document.hidden) void refreshGit(); };
    window.addEventListener('focus', onFocus);
    document.addEventListener('visibilitychange', onFocus);
    const interval = status === 'running'
      ? window.setInterval(() => { if (!document.hidden) void refreshGit(); }, 5_000)
      : null;
    return () => {
      window.removeEventListener('focus', onFocus);
      document.removeEventListener('visibilitychange', onFocus);
      if (interval !== null) window.clearInterval(interval);
    };
  }, [enableExternalReads, refreshGit, sessionId, status]);

  useEffect(() => {
    if (followBottom.current) {
      setShowNewContent(false);
    } else {
      setShowNewContent(true);
    }
  }, [feed.length, lastFeedText]);

  useEffect(() => {
    if ((pendingApproval || gitApproval) && !dockSelectionPinned.current) setDockTab('approval');
  }, [gitApproval, pendingApproval]);

  useEffect(() => {
    const last = events[events.length - 1];
    if (last && ['command.completed.v1', 'workspace.diff.changed.v1', 'workspace.git.changed.v1'].includes(last.event_type)) {
      void refreshGit();
    }
  }, [events, refreshGit]);

  const performGitAction = async (action: AgentClientGitAction) => {
    if (!enableExternalReads || !sessionId) return;
    setGitActionError(null);
    try {
      const result = await runAgentClientGitAction(sessionId, action);
      if (result.recovery_id) setLastRecoveryId(result.recovery_id);
      await refreshGit();
      if (result.state === 'approval_required') setDockTab('approval');
    } catch {
      setGitActionError('Git action failed. Refresh the repository and try again.');
    }
  };

  const decideGitAction = async (approved: boolean) => {
    if (!sessionId || !gitApproval) return;
    setGitActionError(null);
    try {
      await resolveAgentClientGitAction(sessionId, gitApproval.part_id, approved);
      if (approved) {
        const result = await runAgentClientGitAction(sessionId, {
          ...gitApproval.request,
          approval_part_id: gitApproval.part_id,
        });
        if (result.recovery_id) setLastRecoveryId(result.recovery_id);
      }
      await refreshGit();
    } catch {
      setGitActionError('Git approval is stale. Refresh before retrying.');
      await refreshGit();
    }
  };

  const scrollToBottom = () => {
    if (!feed.length) return;
    feedRef.current?.scrollToIndex({ index: feed.length - 1, align: 'end', behavior: 'smooth' });
    followBottom.current = true;
    setShowNewContent(false);
  };

  const renderFeedItem = (item: (typeof feed)[number]) => {
    if (item.kind === 'message') {
      return (
        <article role="listitem" data-entry-id={item.sequence} className={`${styles.message} ${styles[item.role]}`}>
          <div className={styles.messageLabel}>{item.role === 'user' ? 'You' : item.final ? 'Agent' : 'Agent · working'}</div>
          <div className={styles.messageBody}>
            {item.role === 'assistant' ? <AgentMarkdownRenderer content={item.text} /> : <p>{item.text}</p>}
            {item.status === 'streaming' ? <span className={styles.streamingCursor} aria-label="Assistant is responding" /> : null}
          </div>
        </article>
      );
    }
    if (item.kind === 'plan') {
      return (
        <section role="listitem" data-entry-id={item.sequence} className={styles.planBlock} aria-label="Implementation plan">
          <div className={styles.blockTitle}><FileTextOutlined /> Plan</div>
          {item.steps.map((step) => (
            <div className={styles.planStep} key={step.step_id} data-status={step.status}>
              {step.status === 'completed' ? <CheckCircleOutlined /> : step.status === 'in_progress' ? <LoadingOutlined /> : <span className={styles.pendingStep} />}
              <span>{step.text}</span>
            </div>
          ))}
        </section>
      );
    }
    if (item.kind === 'command') {
      return (
        <details role="listitem" data-entry-id={item.sequence} className={styles.activityBlock} open={item.state === 'running'}>
          <summary><CodeOutlined /> {item.state === 'running' ? 'Running command' : 'Ran command'} <span>{item.command}</span></summary>
          {item.exitCode !== undefined ? <p>Exited with code {item.exitCode}</p> : null}
        </details>
      );
    }
    if (item.kind === 'test') {
      return <div role="listitem" data-entry-id={item.sequence} className={styles.activityBlock}><CheckCircleOutlined /> {item.label}: {item.summary}</div>;
    }
    return <div role="listitem" data-entry-id={item.sequence} className={styles.activityBlock}>{item.label}{item.detail ? ` · ${item.detail}` : ''}</div>;
  };

  return (
    <section
      aria-label="Agent Coding Workbench"
      className={`${styles.workbench} ${railCollapsed ? styles.railCollapsed : ''} ${dockCollapsed ? styles.dockCollapsed : ''}`}
      data-testid="pi-agent-workbench"
      style={{ '--rail-width': `${railWidth}px`, '--dock-width': `${dockWidth}px` } as CSSProperties}
    >
      <aside className={styles.taskRail} aria-label="Coding tasks">
        <div className={styles.railTopbar}>
          <button className={styles.brandButton} type="button" aria-label="Finetune Agent">
            <CodeOutlined /><span>Agent</span>
          </button>
          <Tooltip title={railCollapsed ? 'Expand tasks' : 'Collapse tasks'}>
            <button className={styles.iconButton} type="button" aria-label={railCollapsed ? '展开任务列表' : '折叠任务列表'} onClick={() => setLayout((value) => ({ ...value, railCollapsed: !value.railCollapsed }))}>
              {railCollapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
            </button>
          </Tooltip>
        </div>
        <button className={styles.newTaskButton} type="button" aria-label="新建 Pi Build" onClick={onNewSession}>
          <PlusOutlined /><span>New task</span>
        </button>
        <label className={styles.railSearch}><SearchOutlined /><input aria-label="搜索任务" value={search} placeholder="Search tasks" onChange={(event) => setSearch(event.target.value)} /></label>
        <button type="button" className={styles.archiveToggle} aria-pressed={showArchived} onClick={() => setShowArchived((value) => !value)}>{showArchived ? 'Active tasks' : 'Archived'}</button>
        <div className={styles.workspaceHeading}><FolderOpenOutlined /><span>Workspace</span></div>
        <nav className={styles.taskList} aria-label="Pi 会话导航">
          {sessions.filter((item) => {
            const query = search.trim().toLocaleLowerCase();
            return item.preferences.archived === showArchived && (!query || sessionTitle(item).toLocaleLowerCase().includes(query));
          }).map((item) => (
            <div key={item.id} className={`${styles.taskItem} ${item.id === sessionId ? styles.taskItemActive : ''}`}>
              {editingSessionId === item.id ? (
                <input
                  className={styles.taskRename}
                  aria-label="重命名任务"
                  autoFocus
                  value={editingTitle}
                  maxLength={80}
                  onChange={(event) => setEditingTitle(event.target.value)}
                  onBlur={() => {
                    const title = editingTitle.trim();
                    if (title) onUpdateSession?.(item.id, { display_title: title });
                    setEditingSessionId(null);
                  }}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter') event.currentTarget.blur();
                    if (event.key === 'Escape') setEditingSessionId(null);
                  }}
                />
              ) : (
                <button type="button" className={styles.taskOpen} aria-label={sessionTitle(item)} aria-current={item.id === sessionId ? 'page' : undefined} onClick={() => onSelectSession?.(item.id)}>
                  <span className={styles.taskTitle}>{sessionTitle(item)}</span>
                  <span className={styles.taskMeta}>{stateLabel(item.status)}</span>
                </button>
              )}
              <div className={styles.taskActions}>
                <button type="button" aria-label={item.preferences.pinned ? '取消置顶任务' : '置顶任务'} onClick={() => onUpdateSession?.(item.id, { pinned: !item.preferences.pinned })}>{item.preferences.pinned ? '◆' : '◇'}</button>
                <button type="button" aria-label="重命名任务" onClick={() => { setEditingSessionId(item.id); setEditingTitle(sessionTitle(item)); }}>✎</button>
                <button type="button" aria-label={item.preferences.archived ? '恢复任务' : '归档任务'} onClick={() => onUpdateSession?.(item.id, { archived: !item.preferences.archived })}>{item.preferences.archived ? '↩' : '×'}</button>
              </div>
            </div>
          ))}
        </nav>
        <div className={styles.railFooter}><span className={styles.avatar}>J</span><span>Local developer</span></div>
      </aside>

      {!railCollapsed ? <div className={styles.resizeHandle} role="separator" aria-label="调整任务列表宽度" aria-orientation="vertical" aria-valuemin={210} aria-valuemax={380} aria-valuenow={railWidth} tabIndex={0} onPointerDown={(event) => resizePanel('rail', event)} onKeyDown={(event) => resizeWithKeyboard('rail', event)} /> : null}

      <section className={styles.conversationPane}>
        <header className={styles.conversationHeader}>
          <div>
            <h1>Agent 工作台</h1>
            <p><span className={styles.statusDot} data-state={status} />{stateLabel(status)} · {connectionLabel}</p>
          </div>
          <div className={styles.modeLabels}><span>Pi Build</span><span>Train 已禁用</span><span>Hybrid 已禁用</span></div>
        </header>
        {connectionRecovery}
        {workspaceChooser}
        {notices}
        {(historyHasMore || (combinedEvents[0]?.sequence ?? 0) > 0) ? (
          <Button className={styles.loadHistory} type="text" loading={historyLoading} onClick={() => void loadOlder()}>
            Load earlier activity
          </Button>
        ) : null}
        {feed.length === 0 ? (
          <div className={styles.feed}>
            <div className={styles.emptyState}>
              <CodeOutlined />
              <h2>What should I build?</h2>
              <p>Describe the outcome. The agent will inspect the Workspace, make a plan, edit files, and verify the result.</p>
            </div>
          </div>
        ) : (
          <Virtuoso
            ref={feedRef}
            className={styles.feed}
            data={feed}
            computeItemKey={(index, item) => item ? `${item.kind}:${item.id}:${item.sequence}` : `pending:${index}`}
            defaultItemHeight={96}
            increaseViewportBy={{ top: 600, bottom: 900 }}
            followOutput={(atBottom) => (atBottom ? 'auto' : false)}
            atBottomStateChange={(atBottom) => {
              followBottom.current = atBottom;
              if (atBottom) setShowNewContent(false);
            }}
            itemContent={(_, item) => renderFeedItem(item)}
            components={{ Footer: () => <div className={styles.feedEnd} /> }}
          />
        )}
        {showNewContent ? <button className={styles.newContentButton} type="button" onClick={scrollToBottom}>New activity ↓</button> : null}
        <div className={styles.composerWrap}>
          <div className={styles.composer}>
            <Input.TextArea
              ref={composerRef}
              aria-label="提交任务"
              autoFocus
              autoSize={{ minRows: 2, maxRows: 8 }}
              value={draft}
              disabled={disabled}
              placeholder={status === 'running' ? 'Steer the agent…' : 'Ask the agent to build, fix, or investigate…'}
              onChange={(event) => onDraftChange(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  onSubmit();
                }
              }}
            />
            <div className={styles.composerFooter}>
              <span className={styles.contextButton}><FolderOpenOutlined /> Workspace context</span>
              <div><span className={styles.modelLabel}>Pi · server model</span>
                <Tooltip title="Stop current turn"><Button aria-label="停止当前任务" shape="circle" icon={<StopOutlined />} disabled={disabled || status !== 'running'} onClick={onCancel} /></Tooltip>
                <Tooltip title="Send"><Button type="primary" shape="circle" icon={<SendOutlined aria-hidden="true" />} disabled={disabled || !draft.trim()} onClick={onSubmit}><span className={styles.srOnly}>提交任务</span></Button></Tooltip>
              </div>
            </div>
          </div>
        </div>
      </section>

      <aside className={styles.reviewDock} aria-label="Review Dock">
        <header className={styles.dockHeader}>
          <div><GitlabOutlined /><strong>Review</strong></div>
          <div>
            <Tooltip title="Refresh Git"><button type="button" className={styles.iconButton} onClick={() => void refreshGit()}><ReloadOutlined spin={gitLoading} /></button></Tooltip>
            <Tooltip title={dockCollapsed ? 'Expand review' : 'Collapse review'}><button type="button" aria-label={dockCollapsed ? '展开审查面板' : '折叠审查面板'} className={styles.iconButton} onClick={() => setLayout((value) => ({ ...value, dockCollapsed: !value.dockCollapsed }))}>{dockCollapsed ? <MenuFoldOutlined /> : <MenuUnfoldOutlined />}</button></Tooltip>
          </div>
        </header>
        <div className={styles.dockTabs} role="tablist" aria-label="Review views">
          {(['overview', 'changes', 'terminal', 'approval'] as DockTab[]).map((tab) => (
            <button key={tab} type="button" role="tab" aria-selected={dockTab === tab} className={dockTab === tab ? styles.dockTabActive : ''} onClick={() => { dockSelectionPinned.current = true; setDockTab(tab); }}>
              {tab === 'overview' ? 'Overview' : tab === 'changes' ? `Changes${git?.files.length ? ` ${git.files.length}` : ''}` : tab === 'terminal' ? 'Terminal' : `Approval${pendingApproval || gitApproval ? ' !' : ''}`}
            </button>
          ))}
        </div>
        <div className={styles.dockBody}>
          {dockTab === 'overview' ? (
            <>
              <section className={styles.dockSection}>
                <h2>Task</h2><p>{stateLabel(status)}</p>
                <p className={styles.muted}>{connectionLabel}</p>
              </section>
              <section className={styles.dockSection}>
                <h2>Repository</h2>
                {git ? <><p className={styles.branch}>{git.branch}</p><p>{git.dirty ? `${git.files.length} changed files` : 'Working tree clean'}</p></> : <p className={styles.muted}>{gitError || 'Loading repository…'}</p>}
                {git ? <div className={styles.gitForm}><input aria-label="分支名称" placeholder="branch name" value={branchName} onChange={(event) => setBranchName(event.target.value)} /><Button size="small" disabled={!branchName.trim()} onClick={() => { void performGitAction({ action: 'branch_create', branch: branchName.trim() }); setBranchName(''); }}>Create</Button></div> : null}
                {git?.branches?.length ? <select aria-label="切换分支" value={git.branch} onChange={(event) => void performGitAction({ action: 'branch_switch', branch: event.target.value })}>{git.branches.map((branch) => <option key={branch} value={branch}>{branch}</option>)}</select> : null}
                {git?.branches?.filter((branch) => branch !== git.branch).map((branch) => <div className={styles.branchRow} key={branch}><span>{branch}</span><button type="button" aria-label={`删除分支 ${branch}`} onClick={() => void performGitAction({ action: 'branch_delete', branch })}>Delete</button></div>)}
              </section>
              {plan?.kind === 'plan' ? <section className={styles.dockSection}><h2>Plan</h2><p>{plan.steps.filter((step) => step.status === 'completed').length} / {plan.steps.length} complete</p></section> : null}
              {auxiliaryStatus}
            </>
          ) : null}
          {dockTab === 'changes' ? (
            <>
              {gitError || gitActionError ? <p className={styles.dockError}>{gitError || gitActionError}</p> : null}
              {lastRecoveryId ? <div className={styles.recoveryBanner}><span>Recovery point ready</span><Button size="small" onClick={() => void performGitAction({ action: 'recovery_restore', recovery_id: lastRecoveryId })}>Restore</Button></div> : null}
              {git?.files.map((file) => <div className={styles.changedFile} key={file.path}><span>{file.index_status}{file.worktree_status}</span><span title={file.path}>{file.path}</span><span className={styles.fileActions}>{file.index_status !== ' ' && file.index_status !== '?' ? <button type="button" onClick={() => void performGitAction({ action: 'unstage', paths: [file.path] })}>Unstage</button> : null}{file.worktree_status !== ' ' || file.index_status === '?' ? <button type="button" onClick={() => void performGitAction({ action: 'stage', paths: [file.path] })}>Stage</button> : null}<button type="button" onClick={() => void performGitAction({ action: 'discard', paths: [file.path] })}>Discard</button></span></div>)}
              {git?.staged_diff ? <><h3 className={styles.diffHeading}>Staged</h3><pre className={styles.diffView}>{git.staged_diff}</pre></> : null}
              {git?.diff ? <pre className={styles.diffView}>{git.diff}</pre> : <p className={styles.muted}>No unstaged diff.</p>}
              <div className={styles.commitBar}><input aria-label="提交消息" placeholder="Commit message" value={commitMessage} onChange={(event) => setCommitMessage(event.target.value)} /><Button size="small" disabled={!git?.staged_diff || !commitMessage.trim()} onClick={() => { void performGitAction({ action: 'commit', message: commitMessage.trim() }); }}>Commit</Button></div>
            </>
          ) : null}
          {dockTab === 'terminal' ? (
            <div className={styles.terminalView}>
              {commands.length ? commands.map((command) => command.kind === 'command' ? <div key={`${command.id}:${command.sequence}`}><span>$</span> {command.command}{command.exitCode !== undefined ? <small> exit {command.exitCode}</small> : null}</div> : null) : <p className={styles.muted}>Command activity will appear here.</p>}
            </div>
          ) : null}
          {dockTab === 'approval' ? (
            pendingApproval ? (
              <section className={styles.approvalCard} role="alert">
                <h2>Approval required</h2>
                <p>{pendingApproval.tool.summary}</p>
                <code>{pendingApproval.tool.name}</code>
                <div><Button danger onClick={() => onApprove(pendingApproval.part_id, false)}>拒绝</Button><Button type="primary" onClick={() => onApprove(pendingApproval.part_id, true)}>批准</Button></div>
              </section>
            ) : gitApproval ? (
              <section className={styles.approvalCard} role="alert">
                <h2>Git approval required</h2>
                <p>{gitApproval.summary}</p>
                <code>{gitApproval.action}</code>
                {gitActionError ? <p className={styles.dockError}>{gitActionError}</p> : null}
                <div><Button danger onClick={() => void decideGitAction(false)}>拒绝</Button><Button type="primary" onClick={() => void decideGitAction(true)}>批准</Button></div>
              </section>
            ) : <p className={styles.muted}>No action is waiting for approval.</p>
          ) : null}
        </div>
      </aside>
      {!dockCollapsed ? <div className={`${styles.resizeHandle} ${styles.dockResizeHandle}`} role="separator" aria-label="调整审查面板宽度" aria-orientation="vertical" aria-valuemin={300} aria-valuemax={620} aria-valuenow={dockWidth} tabIndex={0} onPointerDown={(event) => resizePanel('dock', event)} onKeyDown={(event) => resizeWithKeyboard('dock', event)} /> : null}
    </section>
  );
}
