import { Button } from 'antd';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { getAgentSession, type AgentSession } from '../../services/api';
import type { RecentAgentSession } from '../runtime/agentRuntime';
import type { PiWorkbenchController } from '../runtime/piWorkbenchController';
import { persistAgentRuntime, readPersistedAgentRuntime } from '../runtime/sessionPersistence';
import PiAgentWorkbench from './PiAgentWorkbench';
import styles from './AgentWorkbench.module.css';

export interface AgentWorkbenchRouteProps {
  /**
   * Retained as an ignored compatibility prop for callers that have not yet
   * removed the legacy route adapter.  The production route never imports or
   * mounts the legacy Agent workbench.
   */
  transport?: unknown;
  persistence?: RoutePersistence;
  piController?: PiWorkbenchController;
}

type RoutePersistence = {
  read: typeof readPersistedAgentRuntime;
  write: typeof persistAgentRuntime;
};

export type WorkbenchIdentity = 'pi' | 'legacy' | 'ambiguous';

export function classifyPiBuildSession(session: {
  agent_id?: unknown;
  task_mode?: unknown;
  metadata?: Record<string, unknown> | null;
} | null | undefined): WorkbenchIdentity {
  if (!session) return 'ambiguous';
  const agentId = session.agent_id;
  const taskMode = session.task_mode;
  const runtimeProvider = session.metadata && typeof session.metadata === 'object'
    ? session.metadata.runtime_provider
    : undefined;

  if (agentId === 'build' && taskMode === 'build' && runtimeProvider === 'pi') {
    return 'pi';
  }

  const explicitAgent = typeof agentId === 'string' && agentId.length > 0;
  const explicitTaskMode = taskMode === 'build' || taskMode === 'train' || taskMode === 'hybrid';
  const explicitProvider = typeof runtimeProvider === 'string' && runtimeProvider.length > 0;

  if (explicitAgent && explicitTaskMode && (agentId !== 'build' || taskMode !== 'build')) {
    return 'legacy';
  }
  if (explicitAgent && explicitTaskMode && explicitProvider && runtimeProvider !== 'pi') {
    return 'legacy';
  }
  return 'ambiguous';
}

function RouteStatus({
  testId,
  message,
  onRetry,
}: {
  testId: string;
  message: string;
  onRetry?: () => void;
}) {
  return (
    <div className={styles.workbench} data-testid={testId} role={onRetry ? 'alert' : 'status'}>
      <p>{message}</p>
      {onRetry ? (
        <Button type="primary" onClick={onRetry}>
          重试
        </Button>
      ) : null}
    </div>
  );
}

function recentSessionFromFacts(session: AgentSession): RecentAgentSession {
  const displayTitle = session.preferences.display_title?.trim() || session.title;
  return {
    id: session.id,
    title: session.title,
    displayTitle,
    status: session.status,
    agentId: session.agent_id,
    ...(session.project_path ? { projectPath: session.project_path } : {}),
    ...(session.task_mode ? { taskMode: session.task_mode } : {}),
    updatedAt: session.updated_at,
    preferences: {
      pinned: session.preferences.pinned,
      archived: session.preferences.archived,
    },
  };
}

function recentPiSession(sessionId: string): RecentAgentSession {
  return {
    id: sessionId,
    title: 'Pi Build',
    displayTitle: 'Pi Build',
    status: 'idle',
    agentId: 'build',
    taskMode: 'build',
    updatedAt: new Date().toISOString(),
    preferences: { pinned: false, archived: false },
    // Workspace id is deliberately not represented as a path in the local summary.
    // The authoritative workspace binding is re-read from the server on refresh.
  };
}

export default function AgentWorkbenchRoute({
  persistence,
  piController,
}: AgentWorkbenchRouteProps) {
  const store = useMemo<RoutePersistence>(
    () => persistence ?? { read: readPersistedAgentRuntime, write: persistAgentRuntime },
    [persistence],
  );
  const [activeSessionId, setActiveSessionId] = useState<string | null>(
    () => store.read().activeSessionId,
  );
  const [recentSessions, setRecentSessions] = useState<RecentAgentSession[]>(
    () => store.read().sessions,
  );
  const [piInstance, setPiInstance] = useState(0);
  const [session, setSession] = useState<AgentSession | null>(null);
  const [lookup, setLookup] = useState<'idle' | 'loading' | 'ready' | 'error'>(
    activeSessionId ? 'loading' : 'idle',
  );
  const [retry, setRetry] = useState(0);

  const selectPiSession = useCallback((sessionId: string) => {
    const next = recentSessions;
    store.write({ activeSessionId: sessionId, sessions: next });
    setRecentSessions(next);
    setSession(null);
    setLookup('loading');
    setActiveSessionId(sessionId);
  }, [recentSessions, store]);

  const startPiSession = useCallback(() => {
    store.write({ activeSessionId: null, sessions: recentSessions });
    setPiInstance((current) => current + 1);
    setSession(null);
    setLookup('idle');
    setActiveSessionId(null);
  }, [recentSessions, store]);

  const rememberPiSession = useCallback((sessionId: string) => {
    const summary = recentPiSession(sessionId);
    const next = [summary, ...recentSessions.filter((item) => item.id !== sessionId)];
    store.write({ activeSessionId: sessionId, sessions: next });
    setRecentSessions(next);
    // Keep the create-intent component mounted until its bind snapshot arrives.
    // The persisted active id is picked up by a fresh route mount/refresh.
  }, [recentSessions, store]);

  useEffect(() => {
    if (!activeSessionId) {
      setSession(null);
      setLookup('idle');
      return undefined;
    }
    let cancelled = false;
    setLookup('loading');
    void getAgentSession(activeSessionId).then(
      (value) => {
        if (cancelled) return;
        setSession(value);
        setRecentSessions((current) => [
          recentSessionFromFacts(value),
          ...current.filter((item) => item.id !== value.id),
        ]);
        setLookup('ready');
      },
      () => {
        if (cancelled) return;
        setSession(null);
        setLookup('error');
      },
    );
    return () => {
      cancelled = true;
    };
  }, [activeSessionId, retry]);

  if (lookup === 'loading') {
    return <RouteStatus testId="workbench-route-loading" message="正在确认会话身份" />;
  }
  if (lookup === 'error') {
    return (
      <RouteStatus
        testId="workbench-route-error"
        message="无法确认会话身份，已停止打开工作台"
        onRetry={() => setRetry((current) => current + 1)}
      />
    );
  }
  if (!activeSessionId || !session) {
    return (
      <PiAgentWorkbench
        key={`pi-create-${piInstance}`}
        workspaceId={null}
        sessionId={null}
        controller={piController}
        sessions={recentSessions}
        onSelectSession={selectPiSession}
        onNewSession={startPiSession}
        onSessionCreated={rememberPiSession}
      />
    );
  }

  const identity = classifyPiBuildSession(session);
  if (identity === 'pi') {
    const workspaceId = typeof session.workspace_id === 'string' ? session.workspace_id.trim() : '';
    if (!workspaceId) {
      return (
        <RouteStatus
          testId="workbench-route-error"
          message="无法取得工作区，已停止打开 Pi Workbench"
          onRetry={() => setRetry((current) => current + 1)}
        />
      );
    }
    return (
      <PiAgentWorkbench
        key={`pi-session-${session.id}`}
        workspaceId={workspaceId}
        sessionId={session.id}
        controller={piController}
        sessions={recentSessions}
        onSelectSession={selectPiSession}
        onNewSession={startPiSession}
        onSessionCreated={rememberPiSession}
      />
    );
  }
  if (identity === 'legacy') {
    return (
      <RouteStatus
        testId="workbench-route-legacy-disabled"
        message="旧版 Agent 会话已停用，请创建新的 Pi Build 任务"
      />
    );
  }
  return (
    <RouteStatus
      testId="workbench-route-error"
      message="会话身份无法可靠识别，已停止打开工作台"
      onRetry={() => setRetry((current) => current + 1)}
    />
  );
}
