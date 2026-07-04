import { resolveApiUrl } from './config';
import { redirectToCloudLogin } from './authRedirect';

const LAUNCH_TOKEN_PARAM = 'studioLaunchToken';

export const getStudioLaunchToken = (): string | null => {
  if (typeof window === 'undefined' || !window.location) {
    return null;
  }
  return new URLSearchParams(window.location.search).get(LAUNCH_TOKEN_PARAM);
};

export const clearStudioLaunchToken = (): void => {
  if (typeof window === 'undefined' || !window.location) {
    return;
  }
  const url = new URL(window.location.href);
  if (!url.searchParams.has(LAUNCH_TOKEN_PARAM)) {
    return;
  }
  url.searchParams.delete(LAUNCH_TOKEN_PARAM);
  window.history.replaceState({}, document.title, `${url.pathname}${url.search}${url.hash}`);
};

export const exchangeStudioLaunchToken = async (token: string): Promise<void> => {
  const response = await fetch(resolveApiUrl('/auth/studio-launch/exchange'), {
    method: 'POST',
    credentials: 'include',
    headers: {
      Accept: 'application/json',
      'Content-Type': 'application/json'
    },
    body: JSON.stringify({ token })
  });
  if (!response.ok) {
    clearStudioLaunchToken();
    redirectToCloudLogin();
    throw new Error(`Studio launch exchange failed: ${response.status}`);
  }
  clearStudioLaunchToken();
};
