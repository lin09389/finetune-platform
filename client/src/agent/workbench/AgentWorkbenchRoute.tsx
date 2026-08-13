import { Button } from 'antd';
import { Suspense, lazy, useEffect, useMemo, useState } from 'react';
import { getAgentSession, type AgentSession } from '../../services/api';
import type { AgentRuntimePersistence } from '../runtime/useAgentWorkbench';
import { persistAgentRuntime, readPersistedAgentRuntime } from '../runtime/sessionPersistence';
import type { AgentTransport } from '../transport/agentTransport';
import PiAgentWorkbench from './PiAgentWorkbench';
import styles from './AgentWorkbench.module.css';

const AgentWorkbenchPage = lazy(() => import('./AgentWorkbenchPage'));

export interface AgentWorkbenchRouteProps {
  transport?: AgentTransport;
  persistence?: AgentRuntimePersistence;
}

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

export default function AgentWorkbenchRoute({
  transport,
  persistence,
}: AgentWorkbenchRouteProps) {
  const store = useMemo<AgentRuntimePersistence>(
    () => persistence ?? { read: readPersistedAgentRuntime, write: persistAgentRuntime },
    [persistence],
  );
  const [activeSessionId, setActiveSessionId] = useState<string | null>(
    () => store.read().activeSessionId,
  );
  const [session, setSession] = useState<AgentSession | null>(null);
  const [lookup, setLookup] = useState<'idle' | 'loading' | 'ready' | 'error'>(
    activeSessionId ? 'loading' : 'idle',
  );
  const [retry, setRetry] = useState(0);

  const boundPersistence = useMemo<AgentRuntimePersistence>(() => ({
    read: store.read,
    write: (value) => {
      store.write(value);
      setActiveSessionId(value.activeSessionId);
    },
  }), [store]);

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
    return <PiAgentWorkbench workspaceId={null} sessionId={null} />;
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
        workspaceId={workspaceId}
        sessionId={session.id}
      />
    );
  }
  if (identity === 'legacy') {
    return (
      <div data-testid="legacy-agent-workbench">
        <Suspense fallback={<RouteStatus testId="workbench-route-loading" message="正在打开工作台" />}>
          <AgentWorkbenchPage transport={transport} persistence={boundPersistence} />
        </Suspense>
      </div>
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
