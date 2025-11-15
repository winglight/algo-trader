type EnvRecord = Record<string, string | undefined>;

interface RuntimeConfig {
  apiBaseUrl?: string;
  wsBaseUrl?: string;
  optimizerEnabled?: boolean;
  strategyApiBaseUrl?: string;
}

const parseBooleanFlag = (value: unknown): boolean | null => {
  if (typeof value === 'boolean') {
    return value;
  }
  if (typeof value === 'string') {
    const normalized = value.trim().toLowerCase();
    if (!normalized) {
      return null;
    }
    if (['1', 'true', 'yes', 'on', 'enabled'].includes(normalized)) {
      return true;
    }
    if (['0', 'false', 'no', 'off', 'disabled'].includes(normalized)) {
      return false;
    }
  }
  return null;
};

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

const readRuntimeConfig = (): RuntimeConfig => {
  const globalConfig = (globalThis as { __ALGOTRADER_RUNTIME_CONFIG__?: RuntimeConfig })
    .__ALGOTRADER_RUNTIME_CONFIG__;
  const runtimeConfig: RuntimeConfig = { ...globalConfig };

  if (runtimeConfig.optimizerEnabled != null && typeof runtimeConfig.optimizerEnabled !== 'boolean') {
    const parsed = parseBooleanFlag(runtimeConfig.optimizerEnabled);
    runtimeConfig.optimizerEnabled = parsed ?? undefined;
  }

  if (typeof document !== 'undefined') {
    const readMetaTag = (name: string): string => {
      const element = document.querySelector(`meta[name="${name}"]`);
      const content = element?.getAttribute('content');
      return content ? content.trim() : '';
    };

    if (!runtimeConfig.apiBaseUrl) {
      const metaValue = readMetaTag('algo-trader:api-base-url');
      if (metaValue) {
        runtimeConfig.apiBaseUrl = metaValue;
      }
    }

    if (!runtimeConfig.wsBaseUrl) {
      const metaValue = readMetaTag('algo-trader:ws-base-url');
      if (metaValue) {
        runtimeConfig.wsBaseUrl = metaValue;
      }
    }

    if (!runtimeConfig.strategyApiBaseUrl) {
      const metaValue = readMetaTag('algo-trader:strategy-api-base-url');
      if (metaValue) {
        runtimeConfig.strategyApiBaseUrl = metaValue;
      }
    }

    if (typeof runtimeConfig.optimizerEnabled !== 'boolean') {
      const metaValue = readMetaTag('algo-trader:optimizer-enabled');
      const parsed = parseBooleanFlag(metaValue);
      if (parsed != null) {
        runtimeConfig.optimizerEnabled = parsed;
      }
    }
  }

  return runtimeConfig;
};

const metaEnv = readMetaEnv();

const normalizeBase = (base: string): string => {
  if (!base) {
    return '';
  }
  return base.endsWith('/') ? base.slice(0, -1) : base;
};

const pickConfiguredBaseUrl = (primary?: string, fallback?: string): string => {
  return normalizeBase((primary ?? fallback ?? '').trim());
};

const resolveConfiguredApiBaseUrl = (): string => {
  const runtimeConfig = readRuntimeConfig();
  return pickConfiguredBaseUrl(runtimeConfig.apiBaseUrl, metaEnv.VITE_API_BASE_URL);
};

const resolveConfiguredWsBaseUrl = (): string => {
  const runtimeConfig = readRuntimeConfig();
  return pickConfiguredBaseUrl(runtimeConfig.wsBaseUrl, metaEnv.VITE_WS_URL);
};

const resolveConfiguredStrategyApiBaseUrl = (): string => {
  const runtimeConfig = readRuntimeConfig();
  return pickConfiguredBaseUrl(runtimeConfig.strategyApiBaseUrl, metaEnv.VITE_STRATEGY_API_BASE_URL);
};

export const isOptimizerIntegrationEnabled = (): boolean => {
  const runtimeConfig = readRuntimeConfig();
  const runtimeFlag = parseBooleanFlag(runtimeConfig.optimizerEnabled);
  if (runtimeFlag != null) {
    return runtimeFlag;
  }

  const envCandidates = [
    metaEnv.VITE_ENABLE_OPTIMIZER,
    metaEnv.VITE_OPTIMIZER_ENABLED,
    metaEnv.VITE_FEATURE_OPTIMIZER
  ];

  for (const candidate of envCandidates) {
    const parsed = parseBooleanFlag(candidate);
    if (parsed != null) {
      return parsed;
    }
  }

  return false;
};

const inferLocalBackendBaseUrl = (): string => {
  if (typeof window === 'undefined' || !window.location) {
    return '';
  }
  const { protocol, hostname } = window.location;
  // 始终默认使用回测服务端口（8108），避免落回到前端自身的 Origin
  const preferredProtocol = protocol === 'https:' ? 'https:' : 'http:';
  const defaultBacktestPort = (metaEnv.VITE_DEFAULT_BACKTEST_PORT ?? '8108').trim() || '8108';
  return `${preferredProtocol}//${hostname}:${defaultBacktestPort}`;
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
  if (!normalizedBase) {
    return normalizedPath;
  }
  if (!normalizedPath) {
    return normalizedBase;
  }
  return `${normalizedBase}${normalizedPath}`;
};

const normalizeUrlPath = (value: string): string => {
  if (!value) {
    return '';
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return '';
  }
  const withLeadingSlash = trimmed.startsWith('/') ? trimmed : `/${trimmed}`;
  if (withLeadingSlash === '/') {
    return '/';
  }
  return withLeadingSlash.endsWith('/') ? withLeadingSlash.slice(0, -1) : withLeadingSlash;
};

const combineUrlPaths = (basePath: string, path: string): string => {
  const normalizedBase = normalizeUrlPath(basePath);
  const normalizedPath = normalizeUrlPath(path);
  if (!normalizedBase) {
    return normalizedPath || '/';
  }
  if (!normalizedPath || normalizedPath === '/') {
    return normalizedBase;
  }
  if (!normalizedBase.endsWith('/')) {
    return `${normalizedBase}${normalizedPath}`;
  }
  return `${normalizedBase}${normalizedPath.slice(1)}`;
};

const buildApiUrlFromConfiguredBase = (value: string, path: string): string | null => {
  const base = value.trim();
  if (!base) {
    return null;
  }
  if (!isAbsoluteUrl(base)) {
    return null;
  }
  const normalizedPath = ensureLeadingSlash(path);
  try {
    const url = new URL(normalizedPath, base);
    return url.toString();
  } catch {
    return `${base}${normalizedPath}`;
  }
};

const stripApiSuffix = (pathname: string): string => {
  const normalized = normalizeUrlPath(pathname);
  if (!normalized) {
    return '/';
  }
  if (!normalized.startsWith('/api')) {
    return normalized;
  }
  return normalized === '/api' ? '/' : normalized.slice('/api'.length);
};

const buildApiUrlFromOrigin = (path: string): string | null => {
  if (typeof window === 'undefined' || !window.location) {
    return null;
  }
  const origin = window.location.origin || inferLocalBackendBaseUrl();
  if (!origin) {
    return null;
  }
  const urlPath = ensureLeadingSlash(path);
  try {
    const url = new URL(urlPath, origin);
    return url.toString();
  } catch {
    return `${origin}${urlPath}`;
  }
};

const buildWsUrlFromHttpBase = (value: string, path: string): string | null => {
  const base = value.trim();
  if (!base) {
    return null;
  }
  if (!isAbsoluteUrl(base)) {
    return null;
  }
  try {
    const originUrl = new URL(base);
    originUrl.protocol = originUrl.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = new URL(path, originUrl.toString());
    return url.toString();
  } catch {
    const normalizedPath = ensureLeadingSlash(path);
    const separator = base.includes('?') ? '&' : '?';
    return `${base.replace(/^http:/, 'ws:').replace(/^https:/, 'wss:')}${normalizedPath}${separator}`;
  }
};

const buildWsUrlFromWsBase = (value: string, path: string): string | null => {
  const base = value.trim();
  if (!base) {
    return null;
  }
  if (!isAbsoluteUrl(base)) {
    return null;
  }
  try {
    const url = new URL(path, base);
    return url.toString();
  } catch {
    const normalizedPath = ensureLeadingSlash(path);
    return `${base}${normalizedPath}`;
  }
};

export const getApiBaseUrl = (): string => {
  const configured = resolveConfiguredApiBaseUrl();
  return configured || inferLocalBackendBaseUrl() || '';
};

export const resolveApiUrl = (path: string): string => {
  const configured = resolveConfiguredApiBaseUrl();
  const normalizedPath = ensureLeadingSlash(path);
  const fromConfigured = buildApiUrlFromConfiguredBase(configured, normalizedPath);
  if (fromConfigured) {
    return fromConfigured;
  }
  // 不再使用 window.origin，统一回落到回测服务默认地址（8108）
  const base = inferLocalBackendBaseUrl();
  return joinPath(base, normalizedPath);
};

export const resolveRequestUrl = (path: string): string => {
  const normalized = ensureLeadingSlash(path);
  // 策略服务直接使用根路径（不附加 /api 前缀）
  if (normalized.startsWith('/strategy') || normalized.startsWith('/strategies')) {
    const strategyBase = resolveConfiguredStrategyApiBaseUrl();
    const fromConfigured = buildApiUrlFromConfiguredBase(strategyBase, normalized);
    if (fromConfigured) {
      return fromConfigured;
    }
    // 如果未配置策略服务基地址，回落到默认回测服务逻辑（附加 /api 前缀）
    const apiPathFallback = joinPath('/api', normalized);
    return resolveApiUrl(apiPathFallback);
  }

  // 市场数据服务（/data/market/*）直接使用根路径，不附加 /api 前缀
  if (normalized.startsWith('/data/market')) {
    const base = resolveConfiguredApiBaseUrl() || inferLocalBackendBaseUrl();
    const fromConfigured = buildApiUrlFromConfiguredBase(base, normalized);
    if (fromConfigured) {
      return fromConfigured;
    }
    return joinPath(base, normalized);
  }

  // 默认后端使用 /api 前缀（回测服务）
  const apiPath = joinPath('/api', normalized);
  return resolveApiUrl(apiPath);
};

const getWsBaseUrl = (): string => resolveConfiguredWsBaseUrl();

export const resolveWsUrl = (path: string): string => {
  const httpBase = resolveConfiguredApiBaseUrl();
  const wsBase = getWsBaseUrl();
  const normalizedPath = ensureLeadingSlash(path);
  const fromWsBase = buildWsUrlFromWsBase(wsBase, normalizedPath);
  if (fromWsBase) {
    return fromWsBase;
  }
  const fromHttpBase = buildWsUrlFromHttpBase(httpBase || inferLocalBackendBaseUrl(), normalizedPath);
  if (fromHttpBase) {
    return fromHttpBase;
  }
  return normalizedPath;
};