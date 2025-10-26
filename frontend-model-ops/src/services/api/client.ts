export interface RequestOptions extends RequestInit {
  query?: Record<string, string | number | boolean | undefined>;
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

  async request<T>(path: string, options: RequestOptions = {}): Promise<T> {
    const { query, headers, ...rest } = options;
    const response = await fetch(this.buildUrl(path, query), {
      headers: {
        'Content-Type': 'application/json',
        ...headers
      },
      ...rest
    });

    if (!response.ok) {
      const errorText = await response.text();
      throw new Error(`Request failed (${response.status}): ${errorText}`);
    }

    if (response.status === 204) {
      return undefined as T;
    }

    return (await response.json()) as T;
  }

  get<T>(path: string, options?: RequestOptions) {
    return this.request<T>(path, { ...options, method: 'GET' });
  }

  post<T>(path: string, body: unknown, options?: RequestOptions) {
    return this.request<T>(path, {
      ...options,
      method: 'POST',
      body: JSON.stringify(body)
    });
  }
}

const modelOpsBaseUrl = import.meta.env.VITE_MODEL_OPS_API_BASE_URL ?? '/ai-model-ops';
const newsBaseUrl = import.meta.env.VITE_NEWS_API_BASE_URL ?? '/news';

export const modelOpsClient = new ApiClient(modelOpsBaseUrl);
export const newsClient = new ApiClient(newsBaseUrl);
