import { newsClient } from './api/client';
import type {
  NewsSourceConfig,
  NewsSourceTestResponse,
  NewsSourcesResponse
} from '../app/routes/news/types';

export interface NewsArticle {
  id: string;
  source?: string | null;
  title: string;
  summary: string;
  content?: string | null;
  symbols: string[];
  sentiment: number;
  sentimentTag?: string | null;
  sentimentReason?: string | null;
  publishedAt: string;
}

export interface NewsQueryFilters {
  symbol?: string;
  limit?: number;
}

export interface NewsQueryResult {
  items: NewsArticle[];
  total: number;
}

export interface NewsSentimentScoreResult {
  total: number;
  scored: number;
  skipped: number;
}

export interface NewsJobStatus {
  jobId: string;
  jobType: string;
  status: string;
  symbol?: string;
  limit: number;
  progress: number;
  processed: number;
  total: number;
  message?: string | null;
  result: Record<string, unknown>;
  createdAt: string;
  updatedAt: string;
}

export type NewsEventType = 'training_job' | 'prediction' | 'model_activation' | 'job_progress' | 'unknown';

export interface NewsServiceEvent {
  channel: string;
  type: NewsEventType;
  receivedAt: string;
  payload: Record<string, unknown>;
}

export interface NewsSourceTestPayload {
  source_id: string;
  params?: Record<string, unknown>;
  limit?: number;
  ingest?: boolean;
  sample_size?: number;
}

export interface NewsJobStartPayload {
  symbol?: string;
  limit?: number;
}

export interface WebSocketSubscription {
  send: (message: unknown) => boolean;
  isOpen: () => boolean;
  dispose: () => void;
}

const toNumber = (value: unknown): number | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string') {
    const parsed = Number.parseFloat(value);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return null;
};

const toStringArray = (value: unknown): string[] => {
  if (!Array.isArray(value)) {
    return [];
  }
  return value.filter((entry): entry is string => typeof entry === 'string' && entry.length > 0);
};

const decodeHtmlEntities = (value: string): string => {
  if (!value) {
    return '';
  }
  if (typeof window !== 'undefined' && typeof window.document !== 'undefined') {
    const textarea = window.document.createElement('textarea');
    textarea.innerHTML = value;
    return textarea.value;
  }
  return value
    .replace(/&nbsp;/gi, ' ')
    .replace(/&amp;/gi, '&')
    .replace(/&lt;/gi, '<')
    .replace(/&gt;/gi, '>')
    .replace(/&quot;/gi, '"');
};

const normalizeNewsText = (value: string): string => {
  const decoded = decodeHtmlEntities(value);
  return decoded
    .replace(/\u00A0/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
};

const mapNewsArticle = (payload: Record<string, unknown>): NewsArticle | null => {
  const rawId = payload.id;
  const id = typeof rawId === 'string' ? rawId : typeof rawId === 'number' ? String(rawId) : null;
  const title = typeof payload.title === 'string' ? normalizeNewsText(payload.title) : null;
  const summary = typeof payload.summary === 'string' ? normalizeNewsText(payload.summary) : '';
  const source = typeof payload.source === 'string' ? payload.source.trim() : '';
  const content = typeof payload.content === 'string' ? normalizeNewsText(payload.content) : '';
  const sentiment = toNumber(payload.sentiment) ?? 0;
  const publishedAtRaw = typeof payload.published_at === 'string'
    ? payload.published_at
    : typeof payload.publishedAt === 'string'
      ? payload.publishedAt
      : null;
  if (!id || !title || !publishedAtRaw) {
    return null;
  }
  return {
    id,
    source: source || null,
    title,
    summary,
    content: content || null,
    symbols: toStringArray(payload.symbols),
    sentiment,
    sentimentTag: typeof payload.sentiment_tag === 'string'
      ? payload.sentiment_tag
      : typeof payload.sentimentTag === 'string'
        ? payload.sentimentTag
        : null,
    sentimentReason: typeof payload.sentiment_reason === 'string'
      ? payload.sentiment_reason
      : typeof payload.sentimentReason === 'string'
        ? payload.sentimentReason
        : null,
    publishedAt: publishedAtRaw
  };
};

const normalizeSymbols = (symbols: string[] | undefined): string[] => {
  if (!Array.isArray(symbols)) {
    return [];
  }
  return symbols
    .map((item) => item.trim().toUpperCase())
    .filter((item) => item.length > 0);
};

const mapNewsJob = (payload: Record<string, unknown>): NewsJobStatus | null => {
  const jobId = typeof payload.job_id === 'string' ? payload.job_id : null;
  const jobType = typeof payload.job_type === 'string' ? payload.job_type : null;
  if (!jobId || !jobType) {
    return null;
  }
  return {
    jobId,
    jobType,
    status: typeof payload.status === 'string' ? payload.status : 'running',
    symbol: typeof payload.symbol === 'string' ? payload.symbol : undefined,
    limit: typeof payload.limit === 'number' ? payload.limit : 20,
    progress: typeof payload.progress === 'number' ? payload.progress : 0,
    processed: typeof payload.processed === 'number' ? payload.processed : 0,
    total: typeof payload.total === 'number' ? payload.total : 0,
    message: typeof payload.message === 'string' ? payload.message : null,
    result:
      payload.result && typeof payload.result === 'object'
        ? ({ ...(payload.result as Record<string, unknown>) } as Record<string, unknown>)
        : {},
    createdAt: typeof payload.created_at === 'string' ? payload.created_at : new Date().toISOString(),
    updatedAt: typeof payload.updated_at === 'string' ? payload.updated_at : new Date().toISOString()
  };
};

interface RawEventEnvelope {
  channel?: unknown;
  payload?: unknown;
  data?: unknown;
  event?: unknown;
  type?: unknown;
}

interface SubscribeToNewsEventsOptions {
  path?: string;
  onEvent?: (event: NewsServiceEvent) => void;
  onError?: (event: Event) => void;
  onClose?: (event: CloseEvent) => void;
  onOpen?: (event: Event) => void;
  topics?: string[];
}

const DEFAULT_NEWS_TOPICS = ['news_service.jobs'] as const;

const normalizeTopics = (topics: string[] | undefined): string[] => {
  const base: string[] = [...DEFAULT_NEWS_TOPICS];
  if (Array.isArray(topics)) {
    for (const topic of topics) {
      if (typeof topic !== 'string') {
        continue;
      }
      const normalized = topic.trim();
      if (!normalized) {
        continue;
      }
      base.push(normalized);
    }
  }
  const seen = new Set<string>();
  const result: string[] = [];
  for (const topic of base) {
    if (seen.has(topic)) {
      continue;
    }
    seen.add(topic);
    result.push(topic);
  }
  return result;
};

const toRecord = (value: unknown): Record<string, unknown> | null => {
  if (!value || typeof value !== 'object') {
    return null;
  }
  return { ...(value as Record<string, unknown>) };
};

const ensureEventType = (payload: Record<string, unknown>): NewsEventType => {
  const rawType =
    typeof payload.type === 'string'
      ? payload.type
      : typeof payload.event === 'string'
        ? payload.event
        : '';
  switch (rawType) {
    case 'training_job':
    case 'prediction':
    case 'model_activation':
    case 'job_progress':
      return rawType;
    default:
      return 'unknown';
  }
};

const normalizeWsHost = (hostname: string): string => {
  const token = hostname.trim().toLowerCase();
  return token === 'localhost' ? '127.0.0.1' : hostname;
};

const buildEventsSocketUrls = (path: string): string[] => {
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  const alternatePath = normalizedPath.startsWith('/news-service/')
    ? normalizedPath.replace('/news-service/', '/')
    : `/news-service${normalizedPath}`;
  const candidates: string[] = [];
  const pushUnique = (value: string): void => {
    const token = value.trim();
    if (!token || candidates.includes(token)) {
      return;
    }
    candidates.push(token);
  };

  const configuredEvents = import.meta.env.VITE_WS_EVENTS_URL;
  if (typeof configuredEvents === 'string' && configuredEvents.trim()) {
    pushUnique(configuredEvents);
  }

  const configuredNewsBase = import.meta.env.VITE_NEWS_API_BASE_URL;
  if (typeof configuredNewsBase === 'string' && configuredNewsBase.trim()) {
    try {
      const url = new URL(configuredNewsBase.trim());
      const protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
      const host = normalizeWsHost(url.hostname);
      const port = url.port || '8107';
      pushUnique(`${protocol}//${host}:${port}${normalizedPath}`);
      pushUnique(`${protocol}//${host}:${port}${alternatePath}`);
    } catch {
      pushUnique(`ws://127.0.0.1:8107${normalizedPath}`);
      pushUnique(`ws://127.0.0.1:8107${alternatePath}`);
    }
  }

  if (typeof window !== 'undefined' && window.location) {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const host = normalizeWsHost(window.location.hostname || '127.0.0.1');
    pushUnique(`${protocol}//${host}:8107${normalizedPath}`);
    pushUnique(`${protocol}//${host}:8107${alternatePath}`);
  }

  pushUnique(`ws://127.0.0.1:8107${normalizedPath}`);
  pushUnique(`ws://127.0.0.1:8107${alternatePath}`);
  return candidates;
};

export const subscribeToNewsEvents = (
  options: SubscribeToNewsEventsOptions = {}
): WebSocketSubscription => {
  const path = options.path ?? '/news-service/ws/events';
  const topics = normalizeTopics(options.topics);
  const urls = buildEventsSocketUrls(path);
  let socket: WebSocket | null = null;
  let currentIndex = 0;
  let disposed = false;

  const connect = (): void => {
    if (disposed || currentIndex >= urls.length) {
      return;
    }
    const currentUrl = urls[currentIndex];
    const ws = new WebSocket(currentUrl);
    socket = ws;
    let opened = false;

    ws.addEventListener('open', (event) => {
      if (socket !== ws || disposed) {
        return;
      }
      opened = true;
      options.onOpen?.(event);
      ws.send(
        JSON.stringify({
          action: 'subscribe',
          topics
        })
      );
    });

    ws.addEventListener('message', (event) => {
      if (socket !== ws || disposed) {
        return;
      }
      if (typeof event.data !== 'string') {
        return;
      }
      let envelope: RawEventEnvelope;
      try {
        envelope = JSON.parse(event.data) as RawEventEnvelope;
      } catch {
        return;
      }
      const messageType = typeof envelope.type === 'string' ? envelope.type : '';
      if (messageType !== 'event') {
        return;
      }
      const channel = typeof envelope.event === 'string'
        ? envelope.event
        : typeof envelope.channel === 'string'
          ? envelope.channel
          : '';
      if (!channel) {
        return;
      }
      const payload = toRecord(envelope.payload) ?? toRecord(envelope.data) ?? {};
      options.onEvent?.({
        channel,
        type: ensureEventType(payload),
        receivedAt: new Date().toISOString(),
        payload
      });
    });

    ws.addEventListener('error', (event) => {
      if (socket !== ws || disposed) {
        return;
      }
      options.onError?.(event);
    });

    ws.addEventListener('close', (event) => {
      if (socket !== ws) {
        return;
      }
      if (!disposed && !opened) {
        currentIndex += 1;
        if (currentIndex < urls.length) {
          connect();
          return;
        }
      }
      options.onClose?.(event);
    });
  };

  connect();

  return {
    send(message: unknown): boolean {
      if (!socket || socket.readyState !== WebSocket.OPEN) {
        return false;
      }
      socket.send(typeof message === 'string' ? message : JSON.stringify(message));
      return true;
    },
    isOpen(): boolean {
      return Boolean(socket && socket.readyState === WebSocket.OPEN);
    },
    dispose(): void {
      disposed = true;
      socket?.close();
    }
  };
};

export const fetchNews = async (filters: NewsQueryFilters): Promise<NewsQueryResult> => {
  const response = await newsClient.get<{ items?: unknown; total?: unknown }>('news', {
    query: {
      symbol: filters.symbol || undefined,
      limit: filters.limit ?? undefined
    }
  });
  const rawItems = Array.isArray(response.items) ? response.items : [];
  const items: NewsArticle[] = [];
  for (const entry of rawItems) {
    if (entry && typeof entry === 'object') {
      const mapped = mapNewsArticle(entry as Record<string, unknown>);
      if (mapped) {
        items.push(mapped);
      }
    }
  }
  const total = typeof response.total === 'number' ? response.total : items.length;
  return { items, total };
};

export const fetchNewsSources = async (): Promise<NewsSourcesResponse> => {
  return newsClient.get<NewsSourcesResponse>('news/sources');
};

export const updateNewsSources = async (
  sources: NewsSourceConfig[]
): Promise<NewsSourcesResponse> => {
  return newsClient.put<NewsSourcesResponse>('news/sources', { sources });
};

export const testNewsSource = async (
  payload: NewsSourceTestPayload
): Promise<NewsSourceTestResponse> => {
  return newsClient.post<NewsSourceTestResponse>('news/sources/test', payload);
};

export const triggerNewsSourceRefresh = async (options: {
  symbols?: string[];
  limit?: number;
} = {}): Promise<void> => {
  const response = await fetchNewsSources();
  const sourceIds = (response.sources ?? [])
    .filter((source) => source.enabled !== false)
    .map((source) => source.source_id)
    .filter((sourceId) => typeof sourceId === 'string' && sourceId.trim().length > 0);
  if (sourceIds.length === 0) {
    throw new Error('未配置可用新闻源，请先在 Sources 面板启用来源');
  }
  const symbols = normalizeSymbols(options.symbols);
  const limit = Math.max(1, Math.min(200, options.limit ?? 20));
  for (const sourceId of sourceIds) {
    const payload: NewsSourceTestPayload = {
      source_id: sourceId,
      ingest: true,
      limit,
      sample_size: 1
    };
    if (symbols.length > 0) {
      payload.params = { symbols };
    }
    await testNewsSource(payload);
  }
};

export const scoreNewsSentiment = async (options: {
  symbol?: string;
  limit?: number;
} = {}): Promise<NewsSentimentScoreResult> => {
  const payload: Record<string, unknown> = {
    limit:
      typeof options.limit === 'number' && Number.isFinite(options.limit)
        ? Math.max(1, Math.min(200, options.limit))
        : 20
  };
  const symbol = typeof options.symbol === 'string' ? options.symbol.trim().toUpperCase() : '';
  if (symbol) {
    payload.symbol = symbol;
  }
  return newsClient.post<NewsSentimentScoreResult>('news/sentiment/score', payload);
};

export const startNewsRefreshJob = async (options: NewsJobStartPayload = {}): Promise<NewsJobStatus> => {
  const payload: Record<string, unknown> = {
    limit:
      typeof options.limit === 'number' && Number.isFinite(options.limit)
        ? Math.max(1, Math.min(200, options.limit))
        : 20
  };
  const symbol = typeof options.symbol === 'string' ? options.symbol.trim().toUpperCase() : '';
  if (symbol) {
    payload.symbol = symbol;
  }
  const response = await newsClient.post<Record<string, unknown>>('news/jobs/refresh', payload);
  const mapped = mapNewsJob(response);
  if (!mapped) {
    throw new Error('刷新任务创建失败');
  }
  return mapped;
};

export const startNewsSentimentJob = async (options: NewsJobStartPayload = {}): Promise<NewsJobStatus> => {
  const payload: Record<string, unknown> = {
    limit:
      typeof options.limit === 'number' && Number.isFinite(options.limit)
        ? Math.max(1, Math.min(200, options.limit))
        : 20
  };
  const symbol = typeof options.symbol === 'string' ? options.symbol.trim().toUpperCase() : '';
  if (symbol) {
    payload.symbol = symbol;
  }
  const response = await newsClient.post<Record<string, unknown>>('news/jobs/sentiment', payload);
  const mapped = mapNewsJob(response);
  if (!mapped) {
    throw new Error('AI 评估任务创建失败');
  }
  return mapped;
};

export const getNewsJob = async (jobId: string): Promise<NewsJobStatus> => {
  const response = await newsClient.get<Record<string, unknown>>(`news/jobs/${jobId}`);
  const mapped = mapNewsJob(response);
  if (!mapped) {
    throw new Error('任务状态读取失败');
  }
  return mapped;
};

export const listRecentNewsJobs = async (limit = 20): Promise<NewsJobStatus[]> => {
  const response = await newsClient.get<{ items?: unknown }>('news/jobs', {
    query: {
      limit: Math.max(1, Math.min(50, limit))
    }
  });
  const rawItems = Array.isArray(response.items) ? response.items : [];
  const jobs: NewsJobStatus[] = [];
  for (const item of rawItems) {
    if (item && typeof item === 'object') {
      const mapped = mapNewsJob(item as Record<string, unknown>);
      if (mapped) {
        jobs.push(mapped);
      }
    }
  }
  return jobs;
};
