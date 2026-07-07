const ABSOLUTE_URL_PATTERN = /^[a-z][a-z0-9+.-]*:\/\//i;
const GATEWAY_ROOT_PREFIXES = ['/agents', '/auth', '/cloud', '/admin', '/studio'];
const CLOUD_PLATFORM_PORT_BY_STUDIO_PORT: Record<string, string> = {
  '5174': '5273',
  '5274': '5273'
};

const isLoopbackHostname = (value: string): boolean => {
  const hostname = value.trim().toLowerCase();
  return hostname === 'localhost' || hostname === '127.0.0.1' || hostname === '0.0.0.0';
};

const shouldIgnoreConfiguredBase = (value: string): boolean => {
  if (!value || typeof window === 'undefined' || !window.location) {
    return false;
  }
  try {
    const configured = new URL(value);
    return isLoopbackHostname(configured.hostname) && !isLoopbackHostname(window.location.hostname);
  } catch {
    return false;
  }
};

const normalizeBase = (value: string): string => {
  const text = value.trim();
  if (!text) {
    return '';
  }
  return text.endsWith('/') ? text.slice(0, -1) : text;
};

const stripStudioSuffix = (base: string): string => {
  if (!base) {
    return base;
  }
  try {
    const url = new URL(base);
    if (url.pathname === '/studio' || url.pathname.endsWith('/studio')) {
      url.pathname = url.pathname.slice(0, -'/studio'.length) || '/';
      url.search = '';
      url.hash = '';
      return normalizeBase(url.toString());
    }
  } catch {
    if (base === '/studio' || base.endsWith('/studio')) {
      return base.slice(0, -'/studio'.length) || '';
    }
  }
  return base;
};

const configuredBaseForPath = (base: string, path: string): string => {
  if (!base) {
    return base;
  }
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  if (!GATEWAY_ROOT_PREFIXES.some((prefix) => normalizedPath === prefix || normalizedPath.startsWith(`${prefix}/`))) {
    return base;
  }
  try {
    const url = new URL(base);
    if (url.pathname === '/studio' || url.pathname.endsWith('/studio')) {
      url.pathname = url.pathname.slice(0, -'/studio'.length) || '/';
      url.search = '';
      url.hash = '';
      return normalizeBase(url.toString());
    }
  } catch {
    if (base === '/studio' || base.endsWith('/studio')) {
      return base.slice(0, -'/studio'.length) || '';
    }
  }
  return base;
};

export const getApiBaseUrl = (): string => {
  const configured = normalizeBase(import.meta.env.VITE_API_BASE_URL ?? '');
  if (configured && !shouldIgnoreConfiguredBase(configured)) {
    return configured;
  }
  if (typeof window !== 'undefined' && window.location) {
    return window.location.origin;
  }
  return '';
};

export const getCloudPlatformBaseUrl = (): string => {
  const configured = normalizeBase((import.meta.env as ImportMetaEnv).VITE_CLOUD_PLATFORM_URL ?? '');
  if (configured && !shouldIgnoreConfiguredBase(configured)) {
    return stripStudioSuffix(configured);
  }
  if (typeof window !== 'undefined' && window.location) {
    const { origin, hostname, port, protocol } = window.location;
    const mappedPort = CLOUD_PLATFORM_PORT_BY_STUDIO_PORT[port];
    if (mappedPort) {
      return `${protocol}//${hostname}:${mappedPort}`;
    }
    return origin;
  }
  return '';
};

export const resolveCloudPlatformUrl = (path = '/'): string => {
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  const base = getCloudPlatformBaseUrl();
  if (!base) {
    return normalizedPath;
  }
  return `${base}${normalizedPath}`;
};

export const resolveApiUrl = (path: string): string => {
  if (!path.trim()) {
    return path;
  }
  if (ABSOLUTE_URL_PATTERN.test(path)) {
    return path;
  }
  const base = configuredBaseForPath(getApiBaseUrl(), path);
  if (!base) {
    return path.startsWith('/') ? path : `/${path}`;
  }
  return `${base}${path.startsWith('/') ? path : `/${path}`}`;
};

export const resolveWsUrl = (path: string): string => {
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  const base = configuredBaseForPath(getApiBaseUrl(), normalizedPath);

  if (base && ABSOLUTE_URL_PATTERN.test(base) && !shouldIgnoreConfiguredBase(base)) {
    try {
      const url = new URL(base);
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
      url.pathname = normalizedPath;
      url.search = '';
      url.hash = '';
      return url.toString();
    } catch {
      // Fall through to window.location-based resolution.
    }
  }

  if (typeof window !== 'undefined' && window.location) {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    return `${protocol}//${window.location.host}${normalizedPath}`;
  }

  return normalizedPath;
};
