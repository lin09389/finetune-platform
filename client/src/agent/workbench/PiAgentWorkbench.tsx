import { Button, Input, Tag, type InputRef } from 'antd';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  listWorkspaces,
  validateWorkspacePath,
  type WorkspaceSummary,
} from '../../services/api';
import PiConnectionRecovery from '../components/PiConnectionRecovery';
import PiContextStatus from '../components/PiContextStatus';
import PiSessionTimeline from '../components/PiSessionTimeline';
import PiSessionTree from '../components/PiSessionTree';
import {
  persistAgentWorkbenchSettings,
  readAgentWorkbenchSettings,
} from '../config/workbenchSettings';
import type { RecentAgentSession } from '../runtime/agentRuntime';
import {
  PiWorkbenchController,
  publicSessionIdFromCreateResult,
} from '../runtime/piWorkbenchController';
import { usePiWorkbench } from '../runtime/usePiWorkbench';
import {
  connectionPresentation,
  contextStatusFromProjection,
  isPiWorkbenchProjection,
  projectionFreshness,
  sessionTreeFromProjection,
  timelineEntriesFromProjection,
} from './piWorkbenchViewModel';
import styles from './PiAgentWorkbench.module.css';

export interface PiAgentWorkbenchProps {
  workspaceId: string | null;
  sessionId: string | null;
  controller?: PiWorkbenchController;
  verifiedWorkspaceId?: string | null;
  initialCreatePrompt?: string;
  sessions?: readonly RecentAgentSession[];
  onSelectSession?: (sessionId: string) => void;
  onNewSession?: () => void;
  onSessionCreated?: (sessionId: string, workspaceId: string) => void;
}

const CREATE_DATA = { agent_id: 'build', task_mode: 'build' } as const;

function normalizeWorkspacePath(path: string): string {
  return path.replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
}

function commandFingerprint(kind: string, data: Record<string, unknown>): string {
  return `${kind}:${JSON.stringify(data)}`;
}

function opaqueCommandKey(scopeNonce: number, kind: string, sequence: number): string {
  return `pi-action-${scopeNonce}-${kind}-${sequence}`;
}

export default function PiAgentWorkbench({
  workspaceId,
  sessionId,
  controller,
  verifiedWorkspaceId = null,
  initialCreatePrompt = '',
  sessions = [],
  onSelectSession,
  onNewSession,
  onSessionCreated,
}: PiAgentWorkbenchProps) {
  const [resolvedWorkspaceId, setResolvedWorkspaceId] = useState<string | null>(
    verifiedWorkspaceId || workspaceId,
  );
  const [workspaceConfirmed, setWorkspaceConfirmed] = useState(
    Boolean(verifiedWorkspaceId || workspaceId),
  );
  const [workspaceOptions, setWorkspaceOptions] = useState<WorkspaceSummary[]>([]);
  const [workspaceCandidateId, setWorkspaceCandidateId] = useState<string | null>(
    verifiedWorkspaceId || workspaceId,
  );
  const [workspaceLoading, setWorkspaceLoading] = useState(false);
  const [workspaceError, setWorkspaceError] = useState<string | null>(null);
  const [draft, setDraft] = useState(initialCreatePrompt);
  const promptInputRef = useRef<InputRef>(null);
  const focusPromptAfterWorkspaceConfirmation = useRef(false);
  const pendingInitialPrompt = useRef<string | null>(initialCreatePrompt.trim() ? initialCreatePrompt.trim() : null);
  const notifiedSessionId = useRef<string | null>(null);
  const pendingCommands = useRef(new Map<string, { commandId: string; idempotencyKey: string; commandKey: string }>());
  const commandSequence = useRef(0);
  const commandScopeNonce = useRef(0);
  const commandScopeKey = `${verifiedWorkspaceId || resolvedWorkspaceId || workspaceId || 'none'}:${sessionId || 'create'}`;
  const effectiveWorkspaceId = verifiedWorkspaceId
    || (workspaceConfirmed ? resolvedWorkspaceId : null)
    || (workspaceConfirmed ? workspaceId : null);
  const { state, actions } = usePiWorkbench({
    controller,
    scope: effectiveWorkspaceId
      ? { workspaceId: effectiveWorkspaceId, sessionId }
      : undefined,
    autoConnect: Boolean(effectiveWorkspaceId && sessionId),
  });

  useEffect(() => {
    if (!focusPromptAfterWorkspaceConfirmation.current || !effectiveWorkspaceId) return;
    focusPromptAfterWorkspaceConfirmation.current = false;
    promptInputRef.current?.focus();
  }, [effectiveWorkspaceId]);

  useEffect(() => {
    commandScopeNonce.current += 1;
    commandSequence.current = 0;
    pendingCommands.current.clear();
  }, [commandScopeKey]);

  useEffect(() => {
    const completed = new Set(
      state.runtime.receipts.flatMap((receipt) => [receipt.command_id, receipt.idempotency_key]),
    );
    for (const [fingerprint, identity] of pendingCommands.current) {
      if (completed.has(identity.commandId) || completed.has(identity.idempotencyKey)) {
        pendingCommands.current.delete(fingerprint);
      }
    }
  }, [state.runtime.receipts]);

  const sendPiCommand = useCallback((kind: Parameters<typeof actions.sendCommand>[0], data: Record<string, unknown>) => {
    const fingerprint = commandFingerprint(kind, data);
    const existing = pendingCommands.current.get(fingerprint);
    if (existing) {
      return actions.sendCommand(kind, data, { commandKey: existing.commandKey });
    }
    commandSequence.current += 1;
    const commandKey = opaqueCommandKey(commandScopeNonce.current, kind, commandSequence.current);
    const identity = actions.sendCommand(kind, data, { commandKey });
    pendingCommands.current.set(fingerprint, { ...identity, commandKey });
    return identity;
  }, [actions]);

  useEffect(() => {
    if (verifiedWorkspaceId || workspaceId || sessionId) {
      setResolvedWorkspaceId(verifiedWorkspaceId || workspaceId);
      setWorkspaceCandidateId(verifiedWorkspaceId || workspaceId);
      setWorkspaceConfirmed(true);
      return undefined;
    }
    let active = true;
    const settings = readAgentWorkbenchSettings();
    setWorkspaceLoading(true);
    setWorkspaceError(null);
    void (async () => {
      try {
        const workspaces = await listWorkspaces();
        if (!active) return;
        setWorkspaceOptions(workspaces.filter((item) => item.status !== 'archived'));
        const configured = settings.workspaceId
          ? workspaces.find((item) => item.id === settings.workspaceId)
          : undefined;
        if (!settings.projectPath.trim()) {
          setWorkspaceCandidateId(configured?.id || null);
          return;
        }
        const validation = await validateWorkspacePath(settings.projectPath.trim());
        if (!active) return;
        if (!validation.ok || !validation.resolved_path) {
          setWorkspaceCandidateId(configured?.id || null);
          return;
        }
        const normalized = normalizeWorkspacePath(validation.resolved_path);
        const workspace = configured?.local_path
          && normalizeWorkspacePath(configured.local_path) === normalized
          ? configured
          : workspaces.find((item) => item.local_path && normalizeWorkspacePath(item.local_path) === normalized);
        if (workspace?.id) {
          setResolvedWorkspaceId(workspace.id);
          setWorkspaceCandidateId(workspace.id);
          setWorkspaceConfirmed(true);
        }
      } catch {
        if (active) setWorkspaceError('无法读取可用工作区，请重试');
      } finally {
        if (active) setWorkspaceLoading(false);
      }
    })();
    return () => {
      active = false;
    };
  }, [sessionId, verifiedWorkspaceId, workspaceId]);

  const confirmWorkspace = async () => {
    const selected = workspaceOptions.find((item) => item.id === workspaceCandidateId);
    if (!selected?.local_path) {
      setWorkspaceError('请选择有本地路径的工作区');
      return;
    }
    setWorkspaceError(null);
    const validation = await validateWorkspacePath(selected.local_path);
    if (!validation.ok || !validation.resolved_path) {
      setWorkspaceError(validation.message || validation.error_code || '工作区路径不可用');
      return;
    }
    focusPromptAfterWorkspaceConfirmation.current = true;
    setResolvedWorkspaceId(selected.id);
    setWorkspaceConfirmed(true);
    persistAgentWorkbenchSettings({
      ...readAgentWorkbenchSettings(),
      projectPath: validation.resolved_path,
      workspaceId: selected.id,
      taskMode: 'build',
    });
  };

  const createdSessionId = useMemo(() => {
    for (const receipt of state.runtime.receipts) {
      if (receipt.kind !== 'session.create' || receipt.state !== 'completed') continue;
      const created = publicSessionIdFromCreateResult(receipt.result);
      if (created) return created;
    }
    return null;
  }, [state.runtime.receipts]);

  useEffect(() => {
    if (createdSessionId) pendingCommands.current.clear();
  }, [createdSessionId]);

  useEffect(() => {
    if (!createdSessionId || !effectiveWorkspaceId || notifiedSessionId.current === createdSessionId) return;
    notifiedSessionId.current = createdSessionId;
    onSessionCreated?.(createdSessionId, effectiveWorkspaceId);
  }, [createdSessionId, effectiveWorkspaceId, onSessionCreated]);

  const projection = state.runtime.projection;
  const projectionReady = isPiWorkbenchProjection(projection);
  const unknownProjection = state.runtime.snapshotApplied && projection !== null && !projectionReady;
  const entries = projectionReady ? timelineEntriesFromProjection(projection) : [];
  const tree = projectionReady ? sessionTreeFromProjection(projection) : { nodes: [], currentNodeId: null, available: false };
  const freshness = projectionFreshness(state);
  const context = projectionReady ? contextStatusFromProjection(projection, freshness) : { freshness };
  const connection = connectionPresentation(state);
  const terminal = state.runtime.terminal
    ? { status: state.runtime.terminal.status, reasonLabel: state.runtime.terminal.reason_code }
      : projectionReady && projection.terminal
        ? {
          status: projection.terminal.status === 'needs_manual_review'
            ? 'failed' as const
            : projection.terminal.status === 'interrupted'
              ? 'cancelled' as const
            : projection.terminal.status,
          reasonLabel: projection.terminal.reason_code,
        }
      : null;
  const createFlowAvailable = Boolean(
    effectiveWorkspaceId
    && !sessionId
    && !createdSessionId
    && !state.runtime.sessionId,
  );
  const authoritativeLive = Boolean(
    effectiveWorkspaceId
    && (sessionId || createdSessionId)
    && state.connection.status === 'open'
    && state.connection.recovery === null
    && state.runtime.snapshotApplied
    && state.runtime.phase === 'live'
    && projectionReady
    && !unknownProjection,
  );
  const commandsDisabled = Boolean(terminal)
    || state.runtime.phase === 'terminal'
    || (!createFlowAvailable && !authoritativeLive);
  const createFailed = state.runtime.receipts.find(
    (receipt) => receipt.kind === 'session.create' && receipt.state === 'failed',
  );
  const pendingApproval = projectionReady ? projection.pending_approval : null;

  useEffect(() => {
    const pending = pendingInitialPrompt.current;
    if (!pending || !authoritativeLive || !state.runtime.sessionId) return;
    if (state.runtime.sessionId !== (sessionId || createdSessionId)) return;
    pendingInitialPrompt.current = null;
    sendPiCommand('prompt', { content: pending });
  }, [authoritativeLive, createdSessionId, sendPiCommand, sessionId, state.runtime.sessionId]);

  const submitPrompt = () => {
    const content = draft.trim();
    if (!content || commandsDisabled || !effectiveWorkspaceId) return;
    if (!sessionId && !createdSessionId) {
      pendingInitialPrompt.current = content;
      void actions.connect({ workspaceId: effectiveWorkspaceId, sessionId: null });
      sendPiCommand('session.create', { ...CREATE_DATA });
      return;
    }
    if (!authoritativeLive) return;
    sendPiCommand('prompt', { content });
  };

  return (
    <div className={styles.page} data-testid="pi-agent-workbench">
      <header>
        <h1 className={styles.title}>
          <strong>Agent 工作台</strong>
          <span> Pi Build</span>
        </h1>
      </header>
      {(sessions.length > 0 || onNewSession) ? (
        <nav className={styles.sessionNav} aria-label="Pi 会话导航">
          {sessions.map((item) => (
            <Button
              key={item.id}
              type={item.id === (sessionId || createdSessionId) ? 'primary' : 'default'}
              aria-current={item.id === (sessionId || createdSessionId) ? 'page' : undefined}
              onClick={() => onSelectSession?.(item.id)}
            >
              {item.displayTitle || item.title || item.id}
            </Button>
          ))}
          {onNewSession ? <Button onClick={onNewSession}>新建 Pi Build</Button> : null}
        </nav>
      ) : null}
      <div className={styles.disabledModes}>
        <Tag>Build</Tag>
        <Tag>Train 已禁用</Tag>
        <Tag>Hybrid 已禁用</Tag>
      </div>
      <PiConnectionRecovery
        phase={connection.phase}
        attempt={connection.attempt}
        reason={connection.reason}
        onRetry={() => {
          if (!effectiveWorkspaceId) return;
          void actions.connect({
            workspaceId: effectiveWorkspaceId,
            sessionId: sessionId || createdSessionId,
          });
        }}
        onResync={() => {
          if (!effectiveWorkspaceId) return;
          void actions.connect({
            workspaceId: effectiveWorkspaceId,
            sessionId: sessionId || createdSessionId,
          });
        }}
        onStop={() => actions.stop()}
      />
      {!effectiveWorkspaceId ? (
        <section className={styles.workspaceChooser} aria-label="工作区选择">
          <label htmlFor="pi-workspace-select">工作区</label>
          <select
            id="pi-workspace-select"
            aria-label="选择工作区"
            value={workspaceCandidateId || ''}
            disabled={workspaceLoading}
            aria-invalid={workspaceError ? true : undefined}
            aria-describedby={workspaceError ? 'pi-workspace-error' : undefined}
            onChange={(event) => {
              setWorkspaceCandidateId(event.target.value || null);
              setWorkspaceError(null);
            }}
          >
            <option value="">请选择工作区</option>
            {workspaceOptions.map((item) => (
              <option key={item.id} value={item.id}>{item.name}</option>
            ))}
          </select>
          <Button
            type="primary"
            disabled={!workspaceCandidateId || workspaceLoading}
            onClick={() => { void confirmWorkspace(); }}
          >
            确认工作区
          </Button>
          {workspaceLoading ? <span className={styles.notice}>正在读取工作区…</span> : null}
          {workspaceError ? (
            <p id="pi-workspace-error" className={styles.error} role="alert">{workspaceError}</p>
          ) : null}
        </section>
      ) : null}
      {createFailed?.error_code ? (
        <p className={styles.error} role="alert">{createFailed.error_code}</p>
      ) : null}
      {unknownProjection ? (
        <p className={styles.error} role="alert">投影版本不可用，已停止渲染会话事件</p>
      ) : (
        <>
          <PiContextStatus
            {...context}
            compactDisabled={commandsDisabled}
            onCompact={() => {
              if (!commandsDisabled) sendPiCommand('compaction', {});
            }}
          />
          <PiSessionTree
            nodes={tree.nodes}
            currentNodeId={tree.currentNodeId}
            branchDisabled={commandsDisabled}
            onBranch={(targetId) => {
              if (!commandsDisabled) sendPiCommand('branch', { target_id: targetId });
            }}
          />
          <PiSessionTimeline
            entries={entries}
            terminal={terminal}
            commandsDisabled={commandsDisabled}
            onApprove={(partId, approved) => {
              if (commandsDisabled || partId !== pendingApproval?.part_id) return;
              sendPiCommand('approval', { part_id: partId, approved });
            }}
            onSteer={(text) => {
              if (!commandsDisabled) sendPiCommand('steering', { text });
            }}
            onFollowUp={(text) => {
              if (!commandsDisabled) sendPiCommand('follow_up', { text });
            }}
            onCancel={() => {
              if (!commandsDisabled) sendPiCommand('cancel', { reason: 'user' });
            }}
          />
        </>
      )}
      <div className={styles.promptRow}>
        <Input
          ref={promptInputRef}
          aria-label="提交任务"
          value={draft}
          disabled={commandsDisabled || !effectiveWorkspaceId}
          onChange={(event) => setDraft(event.target.value)}
          onPressEnter={submitPrompt}
        />
        <Button
          type="primary"
          disabled={commandsDisabled || !effectiveWorkspaceId || !draft.trim()}
          onClick={submitPrompt}
        >
          提交任务
        </Button>
      </div>
    </div>
  );
}
