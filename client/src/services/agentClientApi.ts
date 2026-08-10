import { API_BASE_URL, apiClient } from './api';

export interface AgentClientTicketRequest {
  intent: 'bind' | 'create';
  workspace_id: string;
  session_id?: string;
}

export interface AgentClientTicketGrant {
  schema_version: 'agent.client.v2';
  protocol: 'agent.client.v2';
  ticket: string;
  generation: string;
  expires_at: string;
  websocket_path: '/agent-client/ws' | string;
}

export async function issueAgentClientTicket(
  request: AgentClientTicketRequest,
): Promise<AgentClientTicketGrant> {
  const response = await apiClient.post<AgentClientTicketGrant>('/agent-client/tickets', request, {
    headers: { 'Cache-Control': 'no-store' },
    suppressErrorLogging: true,
  } as never);
  return response.data;
}

export function agentClientWebSocketUrl(path = '/agent-client/ws'): string {
  const base = API_BASE_URL.replace(/^http/i, 'ws').replace(/\/$/, '');
  const normalized = path.startsWith('/') ? path : `/${path}`;
  return `${base}${normalized}`;
}
