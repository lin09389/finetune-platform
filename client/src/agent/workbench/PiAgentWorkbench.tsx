import { Button, Input, Tag } from 'antd';
import { useEffect, useMemo, useRef, useState } from 'react';
import {
  listWorkspaces,
  validateWorkspacePath,
} from '../../services/api';
import PiConnectionRecovery from '../components/PiConnectionRecovery';
import PiContextStatus from '../components/PiContextStatus';
import PiSessionTimeline from '../components/PiSessionTimeline';
import PiSessionTree from '../components/PiSessionTree';
import {
  readAgentWorkbenchSettings,
} from '../config/workbenchSettings';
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
}

const CREATE_DATA = { agent_id: 'build', task_mode: 'build' } as const;

const commandIdentities = new Map<string, { commandKey: string; commandId: string; idempotencyKey: string }>();

function stableIdentity(commandKey: string): { commandKey: string; commandId: string; idempotencyKey: string } {
  const existing = commandIdentities.get(commandKey);
  if (existing) return existing;
  const created = {
    commandKey,
    commandId: `${commandKey}:command`,
    idempotencyKey: `${commandKey}:idempotency`,
  };
  commandIdentities.set(commandKey, created);
  return created;
}

function normalizeWorkspacePath(path: string): string {
  return path.replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
}

export default function PiAgentWorkbench({
  workspaceId,
  sessionId,
  controller,
  verifiedWorkspaceId = null,
  initialCreatePrompt = '',
}: PiAgentWorkbenchProps) {
  const [resolvedWorkspaceId, setResolvedWorkspaceId] = useState<string | null>(
    verifiedWorkspaceId || workspaceId,
  );
  const [draft, setDraft] = useState(initialCreatePrompt);
  const pendingInitialPrompt = useRef<string | null>(initialCreatePrompt.trim() ? initialCreatePrompt.trim() : null);
  const effectiveWorkspaceId = verifiedWorkspaceId || resolvedWorkspaceId || workspaceId;
  const { state, actions } = usePiWorkbench({
    controller,
    scope: effectiveWorkspaceId
      ? { workspaceId: effectiveWorkspaceId, sessionId }
      : undefined,
    autoConnect: Boolean(effectiveWorkspaceId && sessionId),
  });

  useEffect(() => {
    if (verifiedWorkspaceId || workspaceId || sessionId) return undefined;
    const settings = readAgentWorkbenchSettings();
    const generation = { current: true };
    void (async () => {
      try {
        const validation = await validateWorkspacePath(settings.projectPath.trim() || null);
        if (!generation.current || !validation.ok || !validation.resolved_path) return;
        const workspaces = await listWorkspaces();
        if (!generation.current) return;
        const normalized = normalizeWorkspacePath(validation.resolved_path);
        const workspace = workspaces.find((item) => (
          item.id === settings.workspaceId
          && item.local_path
          && normalizeWorkspacePath(item.local_path) === normalized
        )) || workspaces.find((item) => (
          item.local_path && normalizeWorkspacePath(item.local_path) === normalized
        ));
        if (workspace?.id) setResolvedWorkspaceId(workspace.id);
      } catch {
        if (generation.current) setResolvedWorkspaceId(null);
      }
    })();
    return () => {
      generation.current = false;
    };
  }, [sessionId, verifiedWorkspaceId, workspaceId]);

  const createdSessionId = useMemo(() => {
    for (const receipt of state.runtime.receipts) {
      if (receipt.kind !== 'session.create' || receipt.state !== 'completed') continue;
      const created = publicSessionIdFromCreateResult(receipt.result);
      if (created) return created;
    }
    return null;
  }, [state.runtime.receipts]);

  useEffect(() => {
    const pending = pendingInitialPrompt.current;
    if (!pending || !effectiveWorkspaceId) return;
    if (!state.runtime.snapshotApplied || !state.runtime.sessionId) return;
    if (state.runtime.sessionId !== (sessionId || createdSessionId || state.runtime.sessionId)) return;
    if (!createdSessionId && !sessionId) return;
    actions.sendCommand(
      'prompt',
      { content: pending },
      stableIdentity(`prompt:initial:${effectiveWorkspaceId}:${pending}`),
    );
  }, [
    actions,
    createdSessionId,
    effectiveWorkspaceId,
    sessionId,
    state.runtime.sessionId,
    state.runtime.snapshotApplied,
  ]);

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
          status: projection.terminal.status === 'interrupted' || projection.terminal.status === 'needs_manual_review'
            ? 'cancelled' as const
            : projection.terminal.status,
          reasonLabel: projection.terminal.reason_code,
        }
      : null;
  const commandsDisabled = Boolean(terminal) || state.runtime.phase === 'terminal';
  const createFailed = state.runtime.receipts.find(
    (receipt) => receipt.kind === 'session.create' && receipt.state === 'failed',
  );
  const pendingApproval = projectionReady ? projection.pending_approval : null;

  const submitPrompt = () => {
    const content = draft.trim();
    if (!content || commandsDisabled || !effectiveWorkspaceId) return;
    if (!sessionId && !createdSessionId) {
      pendingInitialPrompt.current = content;
      void actions.connect({ workspaceId: effectiveWorkspaceId, sessionId: null });
      actions.sendCommand(
        'session.create',
        { ...CREATE_DATA },
        stableIdentity(`session.create:${effectiveWorkspaceId}`),
      );
      return;
    }
    actions.sendCommand(
      'prompt',
      { content },
      stableIdentity(`prompt:${effectiveWorkspaceId}:${content}`),
    );
  };

  return (
    <div className={styles.page} data-testid="pi-agent-workbench">
      <header>
        <strong>Agent 工作台</strong>
        <span> Pi Build</span>
      </header>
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
        <p className={styles.notice}>请先确认工作区，才能创建 Pi Build 任务。</p>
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
            onCompact={() => actions.sendCommand(
              'compaction',
              {},
              stableIdentity(`compaction:${effectiveWorkspaceId || 'none'}`),
            )}
          />
          <PiSessionTree
            nodes={tree.nodes}
            currentNodeId={tree.currentNodeId}
            branchDisabled={commandsDisabled}
            onBranch={(targetId) => actions.sendCommand(
              'branch',
              { target_id: targetId },
              stableIdentity(`branch:${effectiveWorkspaceId || 'none'}:${targetId}`),
            )}
          />
          <PiSessionTimeline
            entries={entries}
            terminal={terminal}
            commandsDisabled={commandsDisabled}
            onApprove={(partId, approved) => {
              if (partId !== pendingApproval?.part_id) return;
              actions.sendCommand(
                'approval',
                { part_id: partId, approved },
                stableIdentity(`approval:${effectiveWorkspaceId || 'none'}:${partId}:${approved}`),
              );
            }}
            onSteer={(text) => actions.sendCommand(
              'steering',
              { text },
              stableIdentity(`steering:${effectiveWorkspaceId || 'none'}:${text}`),
            )}
            onFollowUp={(text) => actions.sendCommand(
              'follow_up',
              { text },
              stableIdentity(`follow_up:${effectiveWorkspaceId || 'none'}:${text}`),
            )}
            onCancel={() => actions.sendCommand(
              'cancel',
              { reason: 'user' },
              stableIdentity(`cancel:${effectiveWorkspaceId || 'none'}`),
            )}
          />
        </>
      )}
      <div className={styles.promptRow}>
        <Input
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
