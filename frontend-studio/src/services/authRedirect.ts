const AUTH_STORAGE_KEYS = ['access_token', 'auth.token', 'ati_access_token'];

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

export const redirectToCloudLogin = (): void => {
  if (typeof window === 'undefined' || !window.location) {
    return;
  }
  const { hostname, origin, href } = window.location;
  if (isLoopbackHost(hostname)) {
    return;
  }

  clearStoredAuthTokens();

  const loginOrigin = hostname === 'ati-cloud.broyustudio.com'
    ? origin
    : 'https://ati-cloud.broyustudio.com';
  const url = new URL(loginOrigin);
  url.searchParams.set('returnTo', href);
  window.location.replace(url.toString());
};
