import {
  buildProfileFormState,
  buildProfilePayload,
  normalizeProfileDraft,
  validateProfile,
  type ProfileFormState,
  type ProfileFilterRow
} from './ScannerSummaryFormUtils';
import type { ScannerFilterDefinition, StrategyDetailSummary } from '@features/dashboard/types';

type Assertion = (condition: unknown, message: string) => asserts condition;

const assert: Assertion = (condition, message) => {
  if (!condition) {
    throw new Error(message);
  }
};

const baseDefinitions: ScannerFilterDefinition[] = [
  {
    key: 'minVolume',
    label: '最小成交量',
    type: 'number',
    min: 500,
    max: 50000,
    defaultValue: 2000
  },
  {
    key: 'onlyPrimary',
    label: '仅主交易所',
    type: 'boolean',
    defaultValue: true
  },
  {
    key: 'sector',
    label: '行业分类',
    type: 'enum',
    options: [
      { label: '科技', value: 'technology' },
      { label: '金融', value: 'finance' }
    ]
  }
];

const createFormState = (overrides: Partial<ProfileFormState> = {}): ProfileFormState => ({
  instrument: 'STK',
  location: 'NASDAQ',
  scanCode: 'TOP_PERC_GAIN',
  numberOfRows: '10',
  structuredFilters: [
    { key: 'minVolume', value: '2000' },
    { key: 'onlyPrimary', value: 'true' }
  ],
  filters: [],
  ...overrides
});

await (async () => {
  const summary: StrategyDetailSummary = {
    id: 'alpha',
    name: 'Alpha',
    scannerProfile: {
      instrument: 'FUT',
      location_code: 'GLOBEX',
      scan_code: 'HOT',
      filters: { minVolume: 3500 }
    }
  };
  const state = buildProfileFormState(summary, baseDefinitions);
  assert(state.instrument === 'FUT', 'instrument should inherit from summary');
  assert(state.structuredFilters.length === 2, 'structured filters should be populated');
  const minVolume = state.structuredFilters.find((entry) => entry.key === 'minVolume');
  assert(minVolume?.value === '3500', 'existing filter value should override default');
  const onlyPrimary = state.structuredFilters.find((entry) => entry.key === 'onlyPrimary');
  assert(onlyPrimary?.value === 'true', 'metadata default should seed boolean value');
})();

await (async () => {
  const draft = createFormState({
    structuredFilters: [
      { key: 'minVolume', value: '200' },
      { key: 'onlyPrimary', value: 'true' }
    ]
  });
  const validation = validateProfile(draft, undefined, baseDefinitions);
  assert(validation === '最小成交量 不能小于 500', 'validation should enforce minimum bound');
})();

await (async () => {
  const rows: ProfileFilterRow[] = [
    { id: 'k1', key: 'sector', definitionKey: 'sector', value: 'technology' }
  ];
  const draft = createFormState({
    numberOfRows: '25',
    structuredFilters: [
      { key: 'minVolume', value: '4800' },
      { key: 'onlyPrimary', value: 'false' }
    ],
    filters: rows
  });
  const normalized = normalizeProfileDraft(draft);
  const payload = buildProfilePayload(normalized, undefined, baseDefinitions);
  assert(payload.numberOfRows === 25, 'numberOfRows should be converted to number');
  assert(
    JSON.stringify(payload.filters) ===
      JSON.stringify({ minVolume: 4800, onlyPrimary: false, sector: 'technology' }),
    'structured filters should merge into payload map with typed values'
  );
})();

await (async () => {
  const draft = createFormState({
    filters: [{ id: 'invalid', key: 'ranking', definitionKey: '', value: 'volume' }]
  });
  const validation = validateProfile(draft, undefined, baseDefinitions);
  assert(
    validation === '过滤字段 ranking 不受支持',
    'validation should reject unsupported dropdown keys'
  );
})();
