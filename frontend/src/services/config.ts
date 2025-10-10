const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL as string | undefined)?.trim() ?? '';
const WS_BASE_URL = (import.meta.env.VITE_WS_URL as string | undefined)?.trim() ?? '';
const API_USERNAME = (import.meta.env.VITE_API_USERNAME as string | undefined)?.trim() ?? '';
const API_PASSWORD = (import.meta.env.VITE_API_PASSWORD as string | undefined)?.trim() ?? '';

const normalizeBase = (base: string): string => {
  if (!base) {
    return '';
  }
  return base.endsWith('/') ? base.slice(0, -1) : base;
};

const joinPath = (basePath: string, path: string): string => {
  const normalizedBase = basePath.endsWith('/') ? basePath.slice(0, -1) : basePath;
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  return `${normalizedBase}${normalizedPath}`;
};

export const getApiBaseUrl = (): string => normalizeBase(API_BASE_URL);

export const resolveApiUrl = (path: string): string => {
  const base = getApiBaseUrl();
  if (!base) {
    return path;
  }
  return joinPath(base, path);
};

const getWsBaseUrl = (): string => normalizeBase(WS_BASE_URL);

export const resolveWsUrl = (path: string): string => {
  const configured = getWsBaseUrl();
  if (configured) {
    if (configured.startsWith('ws://') || configured.startsWith('wss://')) {
      return joinPath(configured, path);
    }
    if (configured.startsWith('http://') || configured.startsWith('https://')) {
      const url = new URL(configured);
      const scheme = url.protocol === 'https:' ? 'wss' : 'ws';
      const prefix = `${scheme}://${url.host}`;
      return joinPath(`${prefix}${url.pathname}`, path);
    }
  }

  const apiBase = getApiBaseUrl();
  if (apiBase && (apiBase.startsWith('http://') || apiBase.startsWith('https://'))) {
    const url = new URL(apiBase);
    const scheme = url.protocol === 'https:' ? 'wss' : 'ws';
    const prefix = `${scheme}://${url.host}`;
    return joinPath(`${prefix}${url.pathname}`, path);
  }

  if (typeof window !== 'undefined' && window.location) {
    const scheme = window.location.protocol === 'https:' ? 'wss' : 'ws';
    return `${scheme}//${window.location.host}${path.startsWith('/') ? path : `/${path}`}`;
  }

  return path;
};

export const getDefaultCredentials = () => ({
  username: API_USERNAME || 'admin',
  password: API_PASSWORD || 'admin'
});
