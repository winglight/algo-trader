export interface RequestOptions extends RequestInit {
  query?: Record<string, string | number | boolean | undefined>;
  responseType?: 'json' | 'text' | 'blob';
}

function shouldApplyJsonContentType(body: RequestInit['body']) {
  if (!body) {
    return true;
  }
  if (typeof FormData !== 'undefined' && body instanceof FormData) {
    return false;
  }
  if (typeof Blob !== 'undefined' && body instanceof Blob) {
    return false;
  }
  if (typeof ArrayBuffer !== 'undefined' && body instanceof ArrayBuffer) {
    return false;
  }
  return true;
}

function resolveBaseUrl(baseUrl: string) {
  if (/^https?:/i.test(baseUrl)) {
    return baseUrl.replace(/\/$/, '') + '/';
  }
  const origin = typeof window !== 'undefined' ? window.location.origin : 'http://localhost';
  const normalized = baseUrl.startsWith('/') ? baseUrl : `/${baseUrl}`;
  return `${origin}${normalized}`.replace(/\/$/, '') + '/';
}

export class ApiClient {
  private readonly normalizedBase: string;

  constructor(baseUrl: string) {
    this.normalizedBase = resolveBaseUrl(baseUrl);
  }

  private buildUrl(path: string, query?: RequestOptions['query']) {
    const url = new URL(path, this.normalizedBase);
    if (query) {
      Object.entries(query).forEach(([key, value]) => {
        if (value !== undefined) {
          url.searchParams.set(key, String(value));
        }
      });
    }
    return url.toString();
  }

  resolve(path: string, query?: RequestOptions['query']) {
    return this.buildUrl(path, query);
  }

  async request<T>(path: string, options: RequestOptions = {}): Promise<T> {
    const { query, headers, responseType = 'json', ...rest } = options;
    const requestHeaders = new Headers(headers);

    if (shouldApplyJsonContentType(rest.body) && !requestHeaders.has('Content-Type')) {
      requestHeaders.set('Content-Type', 'application/json');
    }

    const response = await fetch(this.buildUrl(path, query), {
      headers: requestHeaders,
      ...rest
    });

    if (!response.ok) {
      const errorText = await response.text();
      throw new Error(`Request failed (${response.status}): ${errorText}`);
    }

    if (response.status === 204) {
      return undefined as T;
    }

    if (responseType === 'text') {
      return (await response.text()) as T;
    }

    if (responseType === 'blob') {
      return (await response.blob()) as T;
    }

    return (await response.json()) as T;
  }

  get<T>(path: string, options?: RequestOptions) {
    return this.request<T>(path, { ...options, method: 'GET' });
  }

  post<T>(path: string, body: unknown, options?: RequestOptions) {
    const isFormData = typeof FormData !== 'undefined' && body instanceof FormData;
    return this.request<T>(path, {
      ...options,
      method: 'POST',
      body: isFormData ? (body as FormData) : JSON.stringify(body)
    });
  }

  put<T>(path: string, body: unknown, options?: RequestOptions) {
    const isFormData = typeof FormData !== 'undefined' && body instanceof FormData;
    return this.request<T>(path, {
      ...options,
      method: 'PUT',
      body: isFormData ? (body as FormData) : JSON.stringify(body)
    });
  }

  delete<T>(path: string, options?: RequestOptions) {
    return this.request<T>(path, {
      ...options,
      method: 'DELETE'
    });
  }
}

function inferModelOpsBaseUrl() {
  const configured = import.meta.env.VITE_MODEL_OPS_API_BASE_URL;
  if (configured) {
    return configured.replace(/\/$/, '');
  }

  // Default to direct AI Model Ops backend (avoid main gateway proxy)
  if (typeof window !== 'undefined' && window.location) {
    const { protocol, hostname } = window.location;
    // Prefer 8106 for local uvicorn runs; fall back to 8000 for Docker compose setups
    const url = new URL(`${protocol}//${hostname}`);
    url.port = '8106';
    url.pathname = '/ai-model-ops';
    url.search = '';
    url.hash = '';
    return url.toString().replace(/\/$/, '');
  }

  return 'http://localhost:8106/ai-model-ops';
}

const modelOpsBaseUrl = inferModelOpsBaseUrl();
const newsBaseUrl = import.meta.env.VITE_NEWS_API_BASE_URL ?? '/news-service';

function inferStrategyBaseUrl() {
  const configured = import.meta.env.VITE_STRATEGY_API_BASE_URL;
  if (configured) {
    return configured.replace(/\/$/, '');
  }

  if (typeof window !== 'undefined' && window.location) {
    const { protocol, hostname } = window.location;
    const url = new URL(`${protocol}//${hostname}`);
    url.port = '8104';
    url.pathname = '/strategies';
    url.search = '';
    url.hash = '';
    return url.toString().replace(/\/$/, '');
  }

  return 'http://localhost:8104/strategies';
}

export const modelOpsClient = new ApiClient(modelOpsBaseUrl);
export const newsClient = new ApiClient(newsBaseUrl);
export const strategyClient = new ApiClient(inferStrategyBaseUrl());
