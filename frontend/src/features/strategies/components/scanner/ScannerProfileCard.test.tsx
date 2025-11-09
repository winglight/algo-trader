import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { JSDOM } from 'jsdom';
import ScannerProfileCard from './ScannerProfileCard';
import type {
  ProfileFormState,
  ScannerProfileOptions
} from './ScannerSummaryFormUtils';
import type { ScannerFilterDefinition } from '@features/dashboard/types';
import type { ScannerProfileUpdatePayload } from '@services/strategyApi';

type Assertion = (condition: unknown, message: string) => asserts condition;

const assert: Assertion = (condition, message) => {
  if (!condition) {
    throw new Error(message);
  }
};

const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
const { window } = dom;

(globalThis as unknown as Record<string, unknown>).window = window;
(globalThis as unknown as Record<string, unknown>).document = window.document;
(globalThis as unknown as Record<string, unknown>).navigator = window.navigator;
(globalThis as unknown as Record<string, unknown>).HTMLElement = window.HTMLElement;
(globalThis as unknown as Record<string, unknown>).Node = window.Node;
(globalThis as unknown as Record<string, unknown>).MutationObserver = window.MutationObserver;
(globalThis as unknown as Record<string, unknown>).getComputedStyle = window.getComputedStyle.bind(window);
(globalThis as unknown as Record<string, unknown>).requestAnimationFrame =
  window.requestAnimationFrame?.bind(window) ?? ((cb: FrameRequestCallback) => setTimeout(() => cb(Date.now()), 16));
(globalThis as unknown as Record<string, unknown>).cancelAnimationFrame =
  window.cancelAnimationFrame?.bind(window) ?? ((id: number) => clearTimeout(id));

const filterDefinitions: ScannerFilterDefinition[] = [
  {
    key: 'minVolume',
    label: '最小成交量',
    type: 'number',
    min: 1000,
    max: 100000,
    defaultValue: 2000,
    description: '24 小时最低成交量'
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
    ],
    description: '限定行业板块'
  }
];

const profileOptions: ScannerProfileOptions = {
  instruments: ['STK', 'FUT'],
  locations: ['NASDAQ', 'NYSE'],
  scanCodes: ['TOP_PERC_GAIN', 'HOT']
};

const baseProfileState: ProfileFormState = {
  instrument: 'STK',
  location: 'NASDAQ',
  scanCode: 'TOP_PERC_GAIN',
  numberOfRows: '10',
  structuredFilters: [
    { key: 'minVolume', value: '2000' },
    { key: 'onlyPrimary', value: 'true' }
  ],
  filters: []
};

await (async () => {
  const user = userEvent.setup();
  let submitted: ScannerProfileUpdatePayload | null = null;

  render(
    <ScannerProfileCard
      initial={baseProfileState}
      status="idle"
      options={profileOptions}
      definitions={filterDefinitions}
      onSave={async (payload) => {
        submitted = payload;
      }}
    />
  );

  await user.click(screen.getByRole('button', { name: '编辑' }));
  await user.click(screen.getByRole('button', { name: '添加过滤条件' }));

  assert(
    screen.getByText('请输入至少 2 个字符检索过滤字段。'),
    'new filter row should prompt for combobox search guidance'
  );

  const comboboxes = screen.getAllByRole('combobox');
  const filterCombobox = comboboxes[comboboxes.length - 1];
  const datalistId = filterCombobox.getAttribute('list');
  assert(datalistId, 'filter combobox should expose datalist suggestions');

  await user.clear(filterCombobox);
  await user.type(filterCombobox, 'se');

  const sectorOption = await screen.findByText('行业分类');
  await user.click(sectorOption);

  const datalist = window.document.getElementById(datalistId!);
  assert(datalist?.querySelector('option[value="sector"]'), 'datalist should include sector key');

  const sectorSelect = screen.getByLabelText('行业分类 选项');
  await user.selectOptions(sectorSelect, 'technology');

  await user.click(screen.getByRole('button', { name: '保存' }));

  await waitFor(() => {
    assert(submitted !== null, 'ScannerProfileCard should submit payload after saving');
  });

  const payload = submitted as ScannerProfileUpdatePayload;
  assert(payload.instrument === 'STK', 'instrument should remain unchanged');
  assert(payload.location === 'NASDAQ', 'location should remain unchanged');
  assert(payload.scanCode === 'TOP_PERC_GAIN', 'scanCode should remain unchanged');
  assert(payload.numberOfRows === 10, 'numberOfRows should convert to numeric form');
  assert(payload.filters !== null, 'filters payload should be populated');
  assert(
    JSON.stringify(payload.filters) ===
      JSON.stringify({ minVolume: 2000, onlyPrimary: true, sector: 'technology' }),
    'filters payload should merge structured and dynamic filter values'
  );
})();

await (async () => {
  render(
    <ScannerProfileCard
      initial={baseProfileState}
      status="idle"
      options={profileOptions}
      optionsError="无法加载扫描器元数据"
      definitions={filterDefinitions}
      onSave={async () => {}}
    />
  );

  const errorBanner = screen.getByRole('alert');
  assert(errorBanner.textContent?.includes('无法加载扫描器元数据'), 'metadata error message should be rendered');
})();

