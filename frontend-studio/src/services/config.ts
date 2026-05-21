const ABSOLUTE_URL_PATTERN = /^[a-z][a-z0-9+.-]*:\/\//i;

const normalizeBase = (value: string): string => {
  const text = value.trim();
  if (!text) {
    return '';
  }
  return text.endsWith('/') ? text.slice(0, -1) : text;
};

export const getApiBaseUrl = (): string => {
  const configured = normalizeBase(import.meta.env.VITE_API_BASE_URL ?? '');
  if (configured) {
    return configured;
  }
  if (typeof window !== 'undefined' && window.location) {
    const { hostname, protocol, origin, port } = window.location;
    if (hostname === 'localhost' || hostname === '127.0.0.1' || hostname === '0.0.0.0') {
      if (port === '5174' || port === '4174') {
        return `${protocol === 'https:' ? 'https:' : 'http:'}//${hostname}:8112`;
      }
    }
    return origin;
  }
  return '';
};

export const resolveApiUrl = (path: string): string => {
  if (!path.trim()) {
    return path;
  }
  if (ABSOLUTE_URL_PATTERN.test(path)) {
    return path;
  }
  const base = getApiBaseUrl();
  if (!base) {
    return path.startsWith('/') ? path : `/${path}`;
  }
  return `${base}${path.startsWith('/') ? path : `/${path}`}`;
};

export const resolveWsUrl = (path: string): string => {
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  const base = getApiBaseUrl();

  if (base && ABSOLUTE_URL_PATTERN.test(base)) {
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
