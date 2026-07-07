import { getCloudPlatformBaseUrl } from './config';

const AUTH_STORAGE_KEYS = ['access_token', 'auth.token', 'ati_access_token'];
let redirectingToLogin = false;
const MAX_RETURN_TO_UNWRAP_DEPTH = 20;

const isLoopbackHost = (host: string): boolean => {
  const normalized = host.toLowerCase();
  return normalized === 'localhost' || normalized === '127.0.0.1' || normalized === '0.0.0.0';
};

export const isAuthSessionFailure = (status: number, message: string): boolean => {
  const normalized = message.toLowerCase();
  return (
    status === 401 ||
    (status === 403 && (
      normalized.includes('invalid session') ||
      normalized.includes('not authenticated') ||
      normalized.includes('authentication')
    ))
  );
};

export const clearStoredAuthTokens = (): void => {
  if (typeof window === 'undefined') {
    return;
  }
  for (const storage of [window.localStorage, window.sessionStorage]) {
    for (const key of AUTH_STORAGE_KEYS) {
      storage.removeItem(key);
    }
  }
};

const parseReturnToUrl = (value: string): URL | null => {
  try {
    return new URL(value, window.location.origin);
  } catch {
    return null;
  }
};

const stripLoginHash = (url: URL): void => {
  if (!url.hash) {
    return;
  }
  const fragments = url.hash
    .slice(1)
    .split('#')
    .map((item) => item.trim().toLowerCase())
    .filter(Boolean);
  if (fragments.length > 0 && fragments.every((item) => item === 'login')) {
    url.hash = '';
  }
};

const normalizeReturnTo = (value: string): string => {
  let current = parseReturnToUrl(value);
  for (let depth = 0; depth < MAX_RETURN_TO_UNWRAP_DEPTH && current; depth += 1) {
    const nested = current.searchParams.get('returnTo');
    if (!nested) {
      break;
    }
    const next = parseReturnToUrl(nested);
    if (!next || next.toString() === current.toString()) {
      break;
    }
    current = next;
  }
  if (!current) {
    return value;
  }
  stripLoginHash(current);
  current.searchParams.delete('returnTo');
  return current.toString();
};

export const redirectToCloudLogin = (): void => {
  if (typeof window === 'undefined' || !window.location) {
    return;
  }
  if (redirectingToLogin) {
    return;
  }
  const { hostname, origin, href } = window.location;

  clearStoredAuthTokens();
  redirectingToLogin = true;

  const loginOrigin = hostname === 'ati.broyustudio.com'
    ? origin
    : isLoopbackHost(hostname)
      ? getCloudPlatformBaseUrl()
    : 'https://ati.broyustudio.com';
  const url = new URL(loginOrigin);
  url.searchParams.set('returnTo', normalizeReturnTo(href));
  url.hash = 'login';
  window.location.replace(url.toString());
};
