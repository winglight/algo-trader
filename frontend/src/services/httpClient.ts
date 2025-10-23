import { resolveRequestUrl } from './config.js';

export interface JsonRequestInit extends RequestInit {
  headers?: HeadersInit;
}

const isFormData = (value: unknown): value is FormData =>
  typeof FormData !== 'undefined' && value instanceof FormData;

const isBlob = (value: unknown): value is Blob =>
  typeof Blob !== 'undefined' && value instanceof Blob;

const shouldSetJsonContentType = (body: unknown): boolean => {
  if (body == null) {
    return false;
  }
  if (isFormData(body) || isBlob(body)) {
    return false;
  }
  return true;
};

export const jsonRequest = (
  path: string,
  init: JsonRequestInit = {}
): Promise<Response> => {
  const { headers: initHeaders, credentials, ...rest } = init;
  const headers = new Headers(initHeaders ?? undefined);

  if (!headers.has('Accept')) {
    headers.set('Accept', 'application/json');
  }

  if (shouldSetJsonContentType(rest.body) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  const requestInit: RequestInit = {
    ...rest,
    headers,
    credentials: credentials ?? 'include'
  };

  return fetch(resolveRequestUrl(path), requestInit);
};

export type JsonRequest = typeof jsonRequest;
