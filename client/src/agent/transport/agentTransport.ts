import {
  approveAgentPermission,
  cancelAgentAsyncTask,
  createAgentSession,
  decideAgentPermission,
  getAgentSession,
  listAgentSessions,
  getAgentWorkspace,
  getAgents,
  interruptAgentSession,
  promptAgentSession,
  recoverAgentExecutionPlanNode,
  rejectAgentPermission,
  startAgentAsyncTask,
  updateAgentSessionPreferences,
  type AgentHitlDecision,
  type AgentPromptRequest,
  type AgentSession,
  type AgentSessionCreate,
  type AgentSessionPreferencesUpdate,
  type AgentWorkspace,
  reportAgentDiagnostics,
} from '../../services/api';
import { decodeAgentSessionEvent, type AgentConnectionState } from '../protocol/agentProtocol';

export interface AgentStreamHandlers {
  onConnectionChange: (state: AgentConnectionState, attempt: number) => void;
  onEvent: (event: ReturnType<typeof decodeAgentSessionEvent> extends infer T ? Exclude<T, null> : never) => void;
  onDone: (status?: string) => void;
  onMalformedEvent: (raw: string) => void;
}

export interface AgentStreamSubscription {
  close: () => void;
}

export function connectAgentSessionStream(
  _sessionId: string,
  _lastEventId: string,
  handlers: AgentStreamHandlers,
): AgentStreamSubscription {
  handlers.onConnectionChange('error', 0);
  handlers.onDone('legacy_transport_removed');
  return { close: () => undefined };
}

export function connectGlobalAgentSessionStream(
  handlers: AgentStreamHandlers,
): AgentStreamSubscription {
  handlers.onConnectionChange('error', 0);
  handlers.onDone('legacy_transport_removed');
  return { close: () => undefined };
}

export const agentTransport = {
  listAgents: getAgents,
  listSessions: listAgentSessions,
  createSession: (payload: AgentSessionCreate): Promise<AgentSession> => createAgentSession(payload),
  getSession: (sessionId: string): Promise<AgentSession> => getAgentSession(sessionId),
  updateSessionPreferences: (
    sessionId: string,
    payload: AgentSessionPreferencesUpdate,
  ): Promise<AgentSession> => updateAgentSessionPreferences(sessionId, payload),
  getWorkspace: (sessionId: string): Promise<AgentWorkspace> => getAgentWorkspace(sessionId),
  prompt: (sessionId: string, payload: AgentPromptRequest): Promise<AgentSession> => promptAgentSession(sessionId, payload),
  interrupt: (sessionId: string): Promise<AgentSession> => interruptAgentSession(sessionId),
  decidePermission: (partId: string, decisions: AgentHitlDecision[]) => decideAgentPermission(partId, decisions),
  approvePermission: approveAgentPermission,
  rejectPermission: rejectAgentPermission,
  recoverNode: recoverAgentExecutionPlanNode,
  startAsyncTask: startAgentAsyncTask,
  cancelAsyncTask: cancelAgentAsyncTask,
  reportDiagnostics: reportAgentDiagnostics,
  connectStream: connectAgentSessionStream,
  connectGlobalStream: connectGlobalAgentSessionStream,
};

export type AgentTransport = typeof agentTransport;
