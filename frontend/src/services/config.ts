type EnvRecord = Record<string, string | undefined>;

const readMetaEnv = (): EnvRecord => {
  const metaEnv = (import.meta as unknown as { env?: EnvRecord })?.env;
  if (metaEnv) {
    return metaEnv;
  }
  const globalEnv = (globalThis as { __VITE_ENV__?: EnvRecord }).__VITE_ENV__;
  if (globalEnv) {
    return globalEnv;
  }
  const globalProcess = (globalThis as { process?: { env?: EnvRecord } }).process;
  if (globalProcess?.env) {
    return globalProcess.env;
  }
  return {};
};

const metaEnv = readMetaEnv();

const API_BASE_URL = (metaEnv.VITE_API_BASE_URL ?? '').trim();
const WS_BASE_URL = (metaEnv.VITE_WS_URL ?? '').trim();

const normalizeBase = (base: string): string => {
  if (!base) {
    return '';
  }
  return base.endsWith('/') ? base.slice(0, -1) : base;
};

const ABSOLUTE_URL_PATTERN = /^[a-z][a-z0-9+.-]*:\/\//i;

export const isAbsoluteUrl = (value: string): boolean =>
  Boolean(value) && (ABSOLUTE_URL_PATTERN.test(value) || value.startsWith('//'));

export const ensureLeadingSlash = (path: string): string => {
  if (!path) {
    return path;
  }
  return path.startsWith('/') ? path : `/${path}`;
};

const joinPath = (basePath: string, path: string): string => {
  const normalizedBase = basePath.endsWith('/') ? basePath.slice(0, -1) : basePath;
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  return `${normalizedBase}${normalizedPath}`;
};

export const getApiBaseUrl = (): string => normalizeBase(API_BASE_URL);

export const resolveApiUrl = (path: string): string => {
  const trimmed = path.trim();
  if (!trimmed) {
    return trimmed;
  }
  if (isAbsoluteUrl(trimmed)) {
    return trimmed;
  }
  const base = getApiBaseUrl();
  if (!base) {
    return ensureLeadingSlash(trimmed);
  }
  return joinPath(base, trimmed);
};

export const resolveRequestUrl = (path: string): string => {
  const resolved = resolveApiUrl(path);
  if (isAbsoluteUrl(resolved)) {
    return resolved;
  }
  return ensureLeadingSlash(resolved);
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

