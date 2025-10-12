import { resolveApiUrl } from './config.js';

export class SystemApiError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message);
    this.name = 'SystemApiError';
  }
}

const absoluteUrl = (path: string): string => {
  const resolved = resolveApiUrl(path);
  if (resolved.startsWith('http://') || resolved.startsWith('https://')) {
    return resolved;
  }
  if (typeof window !== 'undefined' && window.location) {
    const prefix = resolved.startsWith('/') ? '' : '/';
    return `${window.location.origin}${prefix}${resolved}`;
  }
  return resolved;
};

const requestJson = async <T>(path: string, init: RequestInit = {}): Promise<T> => {
  const url = absoluteUrl(path);
  const headers: HeadersInit = {
    Accept: 'application/json',
    ...(init.headers ?? {})
  };

  const response = await fetch(url, { ...init, headers });
  if (!response.ok) {
    let detail = '系统接口请求失败';
    try {
      const payload = await response.json();
      if (payload && typeof payload === 'object' && typeof payload.detail === 'string') {
        detail = payload.detail;
      }
    } catch (error) {
      // ignore parsing errors for non-JSON responses
    }
    throw new SystemApiError(detail, response.status);
  }

  try {
    return (await response.json()) as T;
  } catch (error) {
    throw new SystemApiError('解析系统接口响应失败', response.status);
  }
};

export interface SystemInfoResponse {
  name?: string | null;
  version?: string | null;
  debug?: boolean | null;
  docs_url?: string | null;
  redoc_url?: string | null;
  openapi_url?: string | null;
  request_id?: string | null;
  timestamp?: string | null;
}

export interface SystemInfo {
  name: string;
  version: string;
  debug: boolean;
  docsUrl: string | null;
  redocUrl: string | null;
  openapiUrl: string | null;
  requestId: string | null;
  timestamp: string;
}

const normalizeString = (value: unknown, fallback: string | null = null): string | null => {
  if (typeof value === 'string' && value.trim()) {
    return value;
  }
  return fallback;
};

const mapSystemInfo = (payload: SystemInfoResponse): SystemInfo => {
  const name = normalizeString(payload.name, 'Algo Trading Platform') ?? 'Algo Trading Platform';
  const version = normalizeString(payload.version, 'unknown') ?? 'unknown';
  const timestamp = normalizeString(payload.timestamp, new Date().toISOString()) ?? new Date().toISOString();

  return {
    name,
    version,
    debug: Boolean(payload.debug),
    docsUrl: normalizeString(payload.docs_url),
    redocUrl: normalizeString(payload.redoc_url),
    openapiUrl: normalizeString(payload.openapi_url),
    requestId: normalizeString(payload.request_id),
    timestamp
  };
};

export type ServiceStatus = 'online' | 'error' | 'unknown';

export interface ServiceStatusResponse {
  name?: string | null;
  url?: string | null;
  status?: string | null;
  error?: string | null;
  kind?: string | null;
  fetched_at?: string | null;
}

export interface ServiceStatusEntry {
  name: string;
  url: string | null;
  status: ServiceStatus;
  error: string | null;
  kind: 'application' | 'gateway' | 'service';
  fetchedAt: string | null;
}

const normalizeStatus = (status: string | null | undefined): ServiceStatus => {
  if (!status) {
    return 'unknown';
  }
  const normalized = status.trim().toLowerCase();
  if (normalized === 'online' || normalized === 'ok' || normalized === 'healthy') {
    return 'online';
  }
  if (normalized === 'error' || normalized === 'offline' || normalized === 'failed') {
    return 'error';
  }
  return 'unknown';
};

const normalizeKind = (kind: string | null | undefined): 'application' | 'gateway' | 'service' => {
  if (!kind) {
    return 'service';
  }
  const normalized = kind.trim().toLowerCase();
  if (normalized === 'application' || normalized === 'app') {
    return 'application';
  }
  if (normalized === 'gateway' || normalized === 'proxy') {
    return 'gateway';
  }
  return 'service';
};

const mapServiceStatus = (payload: ServiceStatusResponse): ServiceStatusEntry => ({
  name: normalizeString(payload.name, '未命名服务') ?? '未命名服务',
  url: normalizeString(payload.url),
  status: normalizeStatus(payload.status),
  error: normalizeString(payload.error),
  kind: normalizeKind(payload.kind),
  fetchedAt: normalizeString(payload.fetched_at)
});

interface ServiceStatusListResponse {
  services?: ServiceStatusResponse[] | null;
}

export const fetchSystemInfo = async (): Promise<SystemInfo> => {
  const payload = await requestJson<SystemInfoResponse>('/system/info');
  return mapSystemInfo(payload);
};

export const fetchServiceStatuses = async (): Promise<ServiceStatusEntry[]> => {
  const payload = await requestJson<ServiceStatusListResponse>('/system/services');
  const services = Array.isArray(payload.services) ? payload.services : [];
  return services.map(mapServiceStatus);
};
