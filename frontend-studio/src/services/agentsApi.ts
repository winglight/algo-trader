import { resolveApiUrl } from './config';
import { isAuthSessionFailure, redirectToCloudLogin } from './authRedirect';
import { subscribeWebSocket, type WebSocketSubscription } from './websocketHub';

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
  attachments: Array<{
    name: string;
    content: string;
    mimeType?: string;
    mime_type?: string;
    size?: number;
  }>;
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

export interface StudioAgentLlmLog {
  id?: string | null;
  timestamp?: string | null;
  module?: string | null;
  templateGroup?: string | null;
  templateId?: string | null;
  status?: string | null;
  durationMs?: number | null;
  requestPayload?: unknown;
  responsePayload?: unknown;
  error?: string | null;
  model?: string | null;
  requestId?: string | null;
}

export interface StudioAgentRunStep {
  stepId: string;
  title: string;
  status: 'pending' | 'running' | 'completed' | 'failed';
}

export interface StudioAgentRun {
  runId: string;
  sessionId: string;
  agentId: string;
  actionId: string;
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled';
  progress: number;
  steps: StudioAgentRunStep[];
  createdAt: string;
  updatedAt: string;
  startedAt?: string | null;
  finishedAt?: string | null;
  estimatedDurationMs?: number | null;
  error?: string | null;
}

export interface StudioAgentSession {
  sessionId: string;
  agentId: string;
  title: string;
  messages: StudioAgentMessage[];
  state: string;
  artifacts: StudioAgentArtifact[];
  context: Record<string, unknown>;
  llmLogs: StudioAgentLlmLog[];
  createdAt: string;
  updatedAt: string;
}

export interface StudioAgentSessionListResponse {
  items: StudioAgentSession[];
  updatedAt?: string | null;
}

export interface StudioAgentRunListResponse {
  items: StudioAgentRun[];
  updatedAt?: string | null;
}

type AgentsRequestInit = RequestInit & {
  cacheTtlMs?: number;
};

const inFlightGetRequests = new Map<string, Promise<unknown>>();
const cachedGetResponses = new Map<string, { expiresAt: number; value: unknown }>();

async function requestJson<T>(path: string, init: AgentsRequestInit = {}): Promise<T> {
  const { cacheTtlMs, ...fetchInit } = init;
  const method = String(fetchInit.method ?? 'GET').toUpperCase();
  const url = resolveApiUrl(path);
  const cacheKey = method === 'GET' ? url : null;
  if (cacheKey && cacheTtlMs && cacheTtlMs > 0) {
    const cached = cachedGetResponses.get(cacheKey);
    if (cached && cached.expiresAt > Date.now()) {
      return cached.value as T;
    }
    cachedGetResponses.delete(cacheKey);
  }
  if (cacheKey) {
    const existing = inFlightGetRequests.get(cacheKey);
    if (existing) {
      return existing as Promise<T>;
    }
  }

  const request = (async (): Promise<T> => {
    const response = await fetch(url, {
      ...fetchInit,
      credentials: fetchInit.credentials ?? 'include',
      headers: {
        Accept: 'application/json',
        ...(fetchInit.body ? { 'Content-Type': 'application/json' } : {}),
        ...(fetchInit.headers ?? {})
      }
    });
    if (!response.ok) {
      const text = await response.text();
      const message = text || 'Agents request failed';
      if (isAuthSessionFailure(response.status, message)) {
        redirectToCloudLogin();
      }
      throw new Error(message);
    }
    const value = (await response.json()) as T;
    if (cacheKey && cacheTtlMs && cacheTtlMs > 0) {
      cachedGetResponses.set(cacheKey, { expiresAt: Date.now() + cacheTtlMs, value });
    }
    return value;
  })();

  if (cacheKey) {
    inFlightGetRequests.set(cacheKey, request);
    request.then(
      () => {
        inFlightGetRequests.delete(cacheKey);
      },
      () => {
        inFlightGetRequests.delete(cacheKey);
      }
    );
  }
  return request;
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

export function deleteAgentSession(sessionId: string) {
  return requestJson<{ ok: boolean; sessionId: string; updatedAt?: string | null }>(
    `/agents/chat/sessions/${encodeURIComponent(sessionId)}`,
    { method: 'DELETE' }
  );
}

export function fetchAgentSessions() {
  return requestJson<StudioAgentSessionListResponse>('/agents/chat/sessions');
}

export function fetchAgentRuns() {
  return requestJson<StudioAgentRunListResponse>('/agents/runs');
}

export function appendAgentSessionMessage(
  sessionId: string,
  content: string,
  attachments: StudioAgentMessage['attachments'] = []
) {
  return requestJson<StudioAgentSession>(`/agents/chat/sessions/${encodeURIComponent(sessionId)}/messages`, {
    method: 'POST',
    body: JSON.stringify({ role: 'user', content, attachments })
  });
}

export function triggerAgentSessionAction(sessionId: string, actionId: string) {
  return requestJson<{ run: { runId: string } }>(
    `/agents/chat/sessions/${encodeURIComponent(sessionId)}/actions/${encodeURIComponent(actionId)}`,
    { method: 'POST' }
  );
}

export function cancelAgentRun(runId: string) {
  return requestJson<StudioAgentRun>(
    `/agents/runs/${encodeURIComponent(runId)}/cancel`,
    { method: 'POST' }
  );
}

export function retryAgentRun(runId: string) {
  return requestJson<StudioAgentRun>(
    `/agents/runs/${encodeURIComponent(runId)}/retry`,
    { method: 'POST' }
  );
}

interface AgentSessionUpdateEvent {
  sessionId: string;
  session: StudioAgentSession;
}

interface AgentRunUpdateEvent {
  runId: string;
  sessionId: string;
  run: StudioAgentRun;
}

const toAgentSessionUpdateEvent = (value: unknown): AgentSessionUpdateEvent | null => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  const raw = value as Record<string, unknown>;
  const session = raw.session;
  if (!session || typeof session !== 'object' || Array.isArray(session)) {
    return null;
  }
  const sessionId = typeof raw.sessionId === 'string' ? raw.sessionId : typeof (session as { sessionId?: unknown }).sessionId === 'string' ? (session as { sessionId: string }).sessionId : null;
  if (!sessionId) {
    return null;
  }
  return {
    sessionId,
    session: session as StudioAgentSession
  };
};

const toAgentRunUpdateEvent = (value: unknown): AgentRunUpdateEvent | null => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  const raw = value as Record<string, unknown>;
  const run = raw.run;
  if (!run || typeof run !== 'object' || Array.isArray(run)) {
    return null;
  }
  const runId = typeof raw.runId === 'string' ? raw.runId : typeof (run as { runId?: unknown }).runId === 'string' ? (run as { runId: string }).runId : null;
  const sessionId =
    typeof raw.sessionId === 'string'
      ? raw.sessionId
      : typeof (run as { sessionId?: unknown }).sessionId === 'string'
        ? (run as { sessionId: string }).sessionId
        : null;
  if (!runId || !sessionId) {
    return null;
  }
  return { runId, sessionId, run: run as StudioAgentRun };
};

export const subscribeAgentSessionEvents = (options: {
  sessionId?: string | null;
  onSubscribed?: () => void;
  onEvent: (event: AgentSessionUpdateEvent) => void;
  onError?: (error: Error) => void;
  onClose?: (event: CloseEvent) => void;
}): WebSocketSubscription => {
  const topic = 'agents.session';
  let subscribed = false;
  let disposed = false;
  let readyNotified = false;

  const sendSubscribe = (handle: WebSocketSubscription) => {
    if (!subscribed && handle.send({ action: 'subscribe', topics: [topic] })) {
      subscribed = true;
    }
  };

  const sendUnsubscribe = (handle: WebSocketSubscription) => {
    if (!subscribed) {
      return;
    }
    handle.send({ action: 'unsubscribe', topics: [topic] });
    subscribed = false;
  };

  const subscription = subscribeWebSocket({
    name: 'studio-agents-session-events',
    path: '/agents/ws/events',
    onOpen: () => {
      subscribed = false;
      sendSubscribe(subscription);
    },
    onMessage: (raw) => {
      let parsed: unknown;
      try {
        parsed = JSON.parse(raw);
      } catch {
        return;
      }
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        return;
      }
      const envelope = parsed as Record<string, unknown>;
      if (envelope.type === 'ack' && envelope.action === 'subscribe') {
        const topics = Array.isArray(envelope.topics) ? envelope.topics : [];
        if (!readyNotified && topics.includes(topic)) {
          readyNotified = true;
          options.onSubscribed?.();
        }
        return;
      }
      const payload = envelope.type === 'event' && envelope.event === topic ? toAgentSessionUpdateEvent(envelope.payload) : null;
      if (!payload) {
        return;
      }
      if (options.sessionId && payload.sessionId !== options.sessionId) {
        return;
      }
      options.onEvent(payload);
    },
    onError: () => options.onError?.(new Error('Strategy Studio agent session realtime channel error')),
    onClose: (event) => {
      subscribed = false;
      options.onClose?.(event);
    }
  });

  sendSubscribe(subscription);

  return {
    send: subscription.send,
    isOpen: subscription.isOpen,
    dispose: () => {
      if (disposed) {
        return;
      }
      disposed = true;
      sendUnsubscribe(subscription);
      subscription.dispose();
    }
  };
};

export const subscribeAgentRunEvents = (options: {
  sessionId?: string | null;
  onSubscribed?: () => void;
  onEvent: (event: AgentRunUpdateEvent) => void;
  onError?: (error: Error) => void;
  onClose?: (event: CloseEvent) => void;
}): WebSocketSubscription => {
  const topic = 'agents.run';
  let subscribed = false;
  let disposed = false;
  let readyNotified = false;

  const sendSubscribe = (handle: WebSocketSubscription) => {
    if (!subscribed && handle.send({ action: 'subscribe', topics: [topic] })) {
      subscribed = true;
    }
  };

  const sendUnsubscribe = (handle: WebSocketSubscription) => {
    if (!subscribed) {
      return;
    }
    handle.send({ action: 'unsubscribe', topics: [topic] });
    subscribed = false;
  };

  const subscription = subscribeWebSocket({
    name: 'studio-agents-run-events',
    path: '/agents/ws/events',
    onOpen: () => {
      subscribed = false;
      sendSubscribe(subscription);
    },
    onMessage: (raw) => {
      let parsed: unknown;
      try {
        parsed = JSON.parse(raw);
      } catch {
        return;
      }
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        return;
      }
      const envelope = parsed as Record<string, unknown>;
      if (envelope.type === 'ack' && envelope.action === 'subscribe') {
        const topics = Array.isArray(envelope.topics) ? envelope.topics : [];
        if (!readyNotified && topics.includes(topic)) {
          readyNotified = true;
          options.onSubscribed?.();
        }
        return;
      }
      const payload = envelope.type === 'event' && envelope.event === topic ? toAgentRunUpdateEvent(envelope.payload) : null;
      if (!payload) {
        return;
      }
      if (options.sessionId && payload.sessionId !== options.sessionId) {
        return;
      }
      options.onEvent(payload);
    },
    onError: () => options.onError?.(new Error('Strategy Studio agent run realtime channel error')),
    onClose: (event) => {
      subscribed = false;
      options.onClose?.(event);
    }
  });

  sendSubscribe(subscription);

  return {
    send: subscription.send,
    isOpen: subscription.isOpen,
    dispose: () => {
      if (disposed) {
        return;
      }
      disposed = true;
      sendUnsubscribe(subscription);
      subscription.dispose();
    }
  };
};
