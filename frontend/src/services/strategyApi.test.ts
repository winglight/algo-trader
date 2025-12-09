import { mapScannerFilterDefinitionEntry, getStrategyDetailSnapshot } from './strategyApi';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

(() => {
  const changeEntry = mapScannerFilterDefinitionEntry({
    key: ' changePercAbove ',
    label: 'Change % Above',
    type: 'number'
  });

  assert(changeEntry, 'change filter entry should be mapped');
  if (changeEntry) {
    assert(changeEntry.key === 'changePercAbove', 'change filter key should be preserved');
    assert(changeEntry.label === 'Change % Above', 'change filter label should be preserved');
    assert(changeEntry.type === 'number', 'change filter type should be normalised');
  }

  const afterHoursEntry = mapScannerFilterDefinitionEntry({
    identifier: 'afterHoursChangePercAbove',
    title: 'After Hours Change % Above',
    data_type: 'number'
  });

  assert(afterHoursEntry, 'after-hours change filter entry should be mapped');
  if (afterHoursEntry) {
    assert(
      afterHoursEntry.key === 'afterHoursChangePercAbove',
      'after-hours change filter key should be preserved'
    );
    assert(
      afterHoursEntry.label === 'After Hours Change % Above',
      'after-hours change filter label should be preserved'
    );
    assert(afterHoursEntry.type === 'number', 'after-hours change filter type should be normalised');
  }
})();

void (async () => {
  const originalFetch = globalThis.fetch;
  const payload = {
    config: {
      id: 'alpha-id',
      strategy_id: 'alpha',
      title: 'Alpha',
      parameters: {},
      exit_config: [
        { name: 'mode', label: '退出方式', type: 'select', value: 'fixed_rr' },
        { name: 'risk_amount', label: '风险金额', type: 'float', value: 80 },
        { name: 'rr_ratio', label: 'RR 比例', type: 'float', value: 2 }
      ]
    },
    strategy: {},
    runtime: {},
    risk: {}
  };
  const mockFetch = async () => ({
    ok: true,
    status: 200,
    text: async () => JSON.stringify(payload)
  }) as Response;
  globalThis.fetch = mockFetch as unknown as typeof fetch;
  try {
    const result = await getStrategyDetailSnapshot('test-token', 'alpha');
    const defsArr = (result.detail.exit_config ?? []) as Array<Record<string, unknown>>;
    assert(defsArr.length >= 3, 'exit_config should be mapped');
    const mode = defsArr.find((d) => String((d as { name?: unknown }).name ?? '') === 'mode') as { value?: unknown } | undefined;
    const risk = defsArr.find((d) => String((d as { name?: unknown }).name ?? '') === 'risk_amount') as { value?: unknown } | undefined;
    assert(mode && mode.value === 'fixed_rr', 'mode should map to fixed_rr');
    assert(risk && risk.value === 80, 'risk_amount should map to 80');
  } finally {
    globalThis.fetch = originalFetch;
  }
})();

void (async () => {
  const originalFetch = globalThis.fetch;
  const payload = {
    config: {
      id: 'beta-id',
      strategy_id: 'beta',
      title: 'Beta',
      parameters: {
        exit_config: {
          mode: 'fixed_rr',
          risk_amount: 80
        }
      }
      // Intentionally omit config.exit_config list to test fallback
    },
    strategy: null,
    runtime: {},
    risk: {}
  } as unknown as Record<string, unknown>;
  const mockFetch = async () => ({
    ok: true,
    status: 200,
    text: async () => JSON.stringify(payload)
  }) as Response;
  globalThis.fetch = mockFetch as unknown as typeof fetch;
  try {
    const result = await getStrategyDetailSnapshot('test-token', 'beta');
    const defsArr = (result.detail.exit_config ?? []) as Array<Record<string, unknown>>;
    assert(defsArr.length >= 2, 'exit_config should be built from parameters');
    const mode = defsArr.find((d) => String((d as { name?: unknown }).name ?? '') === 'mode') as { value?: unknown } | undefined;
    const risk = defsArr.find((d) => String((d as { name?: unknown }).name ?? '') === 'risk_amount') as { value?: unknown } | undefined;
    assert(mode && mode.value === 'fixed_rr', 'mode should map to fixed_rr from parameters');
    assert(risk && risk.value === 80, 'risk_amount should map to 80 from parameters');
  } finally {
    globalThis.fetch = originalFetch;
  }
})();
