type EnvRecord = Record<string, string | undefined>;

interface RuntimeConfig {
  demoMode?: boolean | string | number | null;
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
  if (typeof value === 'number') {
    if (value === 1) return true;
    if (value === 0) return false;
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

  if (runtimeConfig.demoMode != null && typeof runtimeConfig.demoMode !== 'boolean') {
    const parsed = parseBooleanFlag(runtimeConfig.demoMode);
    runtimeConfig.demoMode = parsed ?? undefined;
  }

  if (typeof document !== 'undefined') {
    const element = document.querySelector('meta[name="algo-trader:demo-mode"]');
    const content = element?.getAttribute('content');
    if (typeof runtimeConfig.demoMode !== 'boolean' && content) {
      const parsed = parseBooleanFlag(content);
      if (parsed != null) {
        runtimeConfig.demoMode = parsed;
      }
    }
  }

  return runtimeConfig;
};

const metaEnv = readMetaEnv();

export default function isDemoModeEnabled(): boolean {
  const runtimeConfig = readRuntimeConfig();
  const runtimeFlag = parseBooleanFlag(runtimeConfig.demoMode);
  if (runtimeFlag != null) {
    return runtimeFlag;
  }

  const envCandidates = [
    metaEnv.VITE_DEMO_MODE,
    metaEnv.VITE_FEATURE_DEMO,
    metaEnv.VITE_PUBLIC_DEMO
  ];

  for (const candidate of envCandidates) {
    const parsed = parseBooleanFlag(candidate);
    if (parsed != null) {
      return parsed;
    }
  }

  return false;
}