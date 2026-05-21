import { resolveApiUrl } from './config';

export interface StudioAgentAction {
  actionId: string;
  label: string;
  command: string;
  requiresConfirmation?: boolean;
  variant?: 'primary' | 'secondary';
}

export interface StudioAgentMessage {
  messageId: string;
  role: 'system' | 'user' | 'assistant' | 'tool';
  content: string;
  createdAt: string;
  actions: StudioAgentAction[];
}

export interface StudioAgentArtifact {
  artifactId: string;
  type: string;
  title: string;
  content: unknown;
  metadata: Record<string, unknown>;
  createdAt: string;
}

export interface StudioAgentSession {
  sessionId: string;
  agentId: string;
  title: string;
  messages: StudioAgentMessage[];
  state: string;
  artifacts: StudioAgentArtifact[];
  context: Record<string, unknown>;
  createdAt: string;
  updatedAt: string;
}

export interface StudioAgentSessionListResponse {
  items: StudioAgentSession[];
  updatedAt?: string | null;
}

async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(resolveApiUrl(path), {
    ...init,
    headers: {
      Accept: 'application/json',
      ...(init.body ? { 'Content-Type': 'application/json' } : {}),
      ...(init.headers ?? {})
    }
  });
  if (!response.ok) {
    const text = await response.text();
    throw new Error(text || 'Agents request failed');
  }
  return (await response.json()) as T;
}

export function createStrategyStudioAgentSession(
  initialMessage: string,
  title?: string,
  context?: Record<string, unknown>
) {
  return requestJson<StudioAgentSession>('/agents/chat/sessions', {
    method: 'POST',
    body: JSON.stringify({
      agentId: 'strategy_studio_agent',
      title: title ?? 'Strategy Studio V2 Agent',
      initialMessage,
      context: context ?? {}
    })
  });
}

export function fetchAgentSession(sessionId: string) {
  return requestJson<StudioAgentSession>(`/agents/chat/sessions/${encodeURIComponent(sessionId)}`);
}

export function fetchAgentSessions() {
  return requestJson<StudioAgentSessionListResponse>('/agents/chat/sessions');
}

export function appendAgentSessionMessage(sessionId: string, content: string) {
  return requestJson<StudioAgentSession>(`/agents/chat/sessions/${encodeURIComponent(sessionId)}/messages`, {
    method: 'POST',
    body: JSON.stringify({ role: 'user', content })
  });
}

export function triggerAgentSessionAction(sessionId: string, actionId: string) {
  return requestJson<{ run: { runId: string } }>(
    `/agents/chat/sessions/${encodeURIComponent(sessionId)}/actions/${encodeURIComponent(actionId)}`,
    { method: 'POST' }
  );
}
