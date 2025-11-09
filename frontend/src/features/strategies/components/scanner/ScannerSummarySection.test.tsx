import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { JSDOM } from 'jsdom';
import ScannerSummarySection from './ScannerSummarySection';
import { SCANNER_FIELD_HELP } from './scannerFieldHelp';
import type {
  ScannerChildConfigUpdatePayload,
  ScannerProfileUpdatePayload,
  ScannerScheduleUpdatePayload
} from '@services/strategyApi';
import type {
  ScannerRuntimeState,
  StrategyDetailSummary,
  StrategyItem,
  StrategyTemplateItem
} from '@features/dashboard/types';
import strategiesReducer from '@store/slices/strategiesSlice';
import authReducer from '@store/slices/authSlice';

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

const baseStrategy: StrategyItem = {
  id: 'parent-1',
  name: 'Mean Reversion',
  symbol: 'MRV',
  status: 'running',
  mode: 'live',
  returnRate: 0.12
};

const baseSummary: StrategyDetailSummary = {
  id: 'parent-1',
  name: 'Mean Reversion',
  description: '主策略描述',
  scannerSchedule: {
    frequency: 'daily',
    time_of_day: '09:30',
    timezone: 'America/New_York',
    offset_seconds: 60,
    weekdays: [1, 3, 5],
    day_of_month: 15
  },
  scannerProfile: {
    instrument: 'STK',
    location_code: 'NASDAQ',
    scan_code: 'TOP_PERC_GAIN',
    number_of_rows: 50,
    filters: { marketCap: '>1B', minVolume: 15000, onlyPrimary: true },
    ranking: 'Volume'
  },
  scannerFilterDefinitions: [
    {
      key: 'minVolume',
      label: '最小成交量',
      type: 'number',
      min: 1000,
      max: 50000,
      defaultValue: 1000
    },
    {
      key: 'onlyPrimary',
      label: '仅主交易所',
      type: 'boolean',
      defaultValue: false
    },
    {
      key: 'changePercAbove',
      label: 'Change % Above',
      type: 'number',
      min: 0,
      max: 100
    },
    {
      key: 'afterHoursChangePercAbove',
      label: 'After Hours Change % Above',
      type: 'number',
      min: -100,
      max: 100
    }
  ],
  childStrategyType: 'swing-child',
  childParameters: { threshold: 0.5, leverage: 2 },
  maxChildren: 8,
  selectionLimit: 12
};

const baseRuntime: ScannerRuntimeState = {
  status: 'ready',
  trigger_reason: 'manual',
  last_run: '2024-06-14T10:00:00.000Z',
  total_candidates: 24,
  last_error: null,
  metadata: { note: '手动执行' },
  selections: [
    { symbol: 'AAPL', rank: 1, score: 98, details: { sector: 'Tech', rating: 'A+' } },
    { symbol: 'MSFT', rank: 2, score: 92, details: { sector: 'Tech', rating: 'A' } }
  ],
  schedule_interval: '15m',
  schedule_timezone: 'America/New_York'
};

const baseTemplates: StrategyTemplateItem[] = [
  {
    id: 'swing-child',
    name: 'Swing Child',
    description: 'swing template'
  },
  {
    id: 'momentum-child',
    name: 'Momentum Child',
    description: 'momentum template',
    parameters: [
      { name: 'window', defaultValue: 5, value: 5 },
      { name: 'threshold', defaultValue: '2.5', value: '2.5' }
    ]
  },
  {
    id: 'scanner-internal',
    name: 'Scanner Internal',
    description: 'internal template'
  },
  {
    id: 'custom-manual',
    name: '自定义模板',
    description: 'custom template'
  }
];

const baseStrategiesState = strategiesReducer(undefined, { type: '@@INIT' } as never);
const metadataReadyState = {
  scannerMetadata: {
    instruments: ['FUT', 'STK'],
    locations: ['GLOBEX', 'NASDAQ'],
    scanCodes: ['HOT_BY_VOLUME', 'TOP_PERC_GAIN'],
    filterDefinitions: [
      {
        key: 'minVolume',
        label: '最小成交量',
        type: 'number',
        min: 500,
        max: 100000,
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
      },
      {
        key: 'changePercAbove',
        label: 'Change % Above',
        type: 'number',
        min: 0,
        max: 100
      },
      {
        key: 'afterHoursChangePercAbove',
        label: 'After Hours Change % Above',
        type: 'number',
        min: -100,
        max: 100
      }
    ]
  },
  scannerMetadataStatus: 'succeeded' as const,
  scannerMetadataError: undefined
};

const renderWithStore = (ui: React.ReactElement) => {
  const store = configureStore({
    reducer: { strategies: strategiesReducer, auth: authReducer },
    preloadedState: {
      strategies: { ...baseStrategiesState, ...metadataReadyState }
    }
  });
  return render(<Provider store={store}>{ui}</Provider>);
};

const assertHelpPopoverBehavior = async (
  user: ReturnType<typeof userEvent.setup>,
  view: ReturnType<typeof within>,
  button: HTMLButtonElement,
  label: string,
  expectedText: string
) => {
  await user.click(button);
  await waitFor(() => {
    assert(button.getAttribute('aria-expanded') === 'true', `help button for ${label} should expand when toggled on`);
  });
  const dialog = view.getByRole('dialog', { name: label });
  assert(
    dialog.textContent?.includes(expectedText),
    `help dialog for ${label} should render registry text`
  );
  const closeButton = within(dialog).getByRole('button', { name: 'Close' });
  await waitFor(() => {
    assert(document.activeElement === dialog, `dialog for ${label} should receive initial focus`);
  });
  await user.tab();
  await waitFor(() => {
    assert(
      document.activeElement === closeButton,
      `close button for ${label} help should receive focus after tabbing`
    );
  });
  await user.tab();
  await waitFor(() => {
    assert(document.activeElement === dialog, `focus should wrap back to the dialog for ${label}`);
  });
  await user.keyboard('{Escape}');
  await waitFor(() => {
    assert(!view.queryByRole('dialog', { name: label }), `dialog for ${label} should close on Escape`);
  });
  await waitFor(() => {
    assert(button.getAttribute('aria-expanded') === 'false', `help button for ${label} should collapse after Escape`);
  });
  await waitFor(() => {
    assert(document.activeElement === button, `focus should return to help button for ${label} after closing`);
  });

  await user.click(button);
  await waitFor(() => {
    assert(button.getAttribute('aria-expanded') === 'true', `help button for ${label} should expand when reopened`);
  });
  const reopenedDialog = view.getByRole('dialog', { name: label });
  assert(
    reopenedDialog.textContent?.includes(expectedText),
    `help dialog for ${label} should render registry text when reopened`
  );
  await waitFor(() => {
    assert(document.activeElement === reopenedDialog, `dialog for ${label} should regain focus when reopened`);
  });
  await user.click(document.body);
  await waitFor(() => {
    assert(!view.queryByRole('dialog', { name: label }), `dialog for ${label} should close on outside click`);
  });
  await waitFor(() => {
    assert(button.getAttribute('aria-expanded') === 'false', `help button for ${label} should collapse after outside click`);
  });
  await waitFor(() => {
    assert(document.activeElement === button, `focus should return to help button for ${label} after outside click`);
  });
};

 (async () => {
  const runCalls: number[] = [];
  const toggleCalls: boolean[] = [];

  const { container } = renderWithStore(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt="2024-06-14T10:05:00.000Z"
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      templates={baseTemplates}
      onRunScan={() => {
        runCalls.push(Date.now());
      }}
      onToggleStreaming={(next) => {
        toggleCalls.push(next);
      }}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const view = within(container);
    assert(view.getByText('Scanner 调度'), 'should render schedule card header');
    assert(view.getByText('每天'), 'should render schedule frequency label');
    assert(view.getByText('09:30'), 'should render schedule time of day');
    assert(view.getByText('America/New_York'), 'should render schedule timezone');
    const scheduleCard = view.getByText('Scanner 调度').closest('section');
    assert(scheduleCard, 'schedule card should exist');
    const weekdayRow = within(scheduleCard as HTMLElement)
      .getByText('工作日')
      .parentElement?.querySelector('dd');
    assert(weekdayRow?.textContent?.trim() === '—', 'should render weekday placeholder');
    const dayRow = within(scheduleCard as HTMLElement)
      .getByText('月度日')
      .parentElement?.querySelector('dd');
    assert(dayRow?.textContent?.trim() === '—', 'should render day-of-month placeholder');

    assert(view.getByText('IB 订阅参数'), 'should render profile card header');
    assert(view.getByText('STK'), 'should render instrument value');
    assert(view.getByText('NASDAQ'), 'should render location value');
    assert(view.getByText('最小成交量'), 'should render structured filter label');
    assert(view.getByText('15,000'), 'should render numeric structured value');
    assert(view.getByText('仅主交易所'), 'should render boolean structured label');
    assert(view.getByText('是'), 'should render boolean structured value');

    assert(view.getByText('子策略'), 'should render child template header');
    assert(view.getByText('Swing Child'), 'should render child strategy type label');

    fireEvent.click(view.getByRole('button', { name: 'Run Scan' }));
    await waitFor(() => {
      assert(runCalls.length === 1, 'run scan handler should be invoked');
    });

    const streamingButton = view
      .queryAllByRole('button')
      .find((button) => button.textContent?.includes('Streaming'));
    if (streamingButton) {
      fireEvent.click(streamingButton);
      await waitFor(() => {
        assert(toggleCalls.length === 1 && toggleCalls[0] === true, 'toggle handler should receive next state');
      });
    }
  } finally {
    cleanup();
    container.remove();
  }
})();

(async () => {
  const user = userEvent.setup({ document: window.document });
  const runCalls: string[][] = [];

  const { container } = renderWithStore(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt="2024-06-14T10:05:00.000Z"
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      childRunStatusMap={{}}
      childRunErrorMap={{}}
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onRunChildStrategies={async (symbols) => {
        runCalls.push(symbols);
      }}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const view = within(container);
    const runSelectedButton = view.getByRole('button', { name: '运行所选子策略' }) as HTMLButtonElement;
    assert(runSelectedButton.disabled, 'run selected button should be disabled with no selections');

    const checkbox = view.getByRole('checkbox', { name: 'AAPL' });
    await user.click(checkbox);
    await waitFor(() => {
      assert(!runSelectedButton.disabled, 'run selected button should enable when a symbol is selected');
    });

    await user.click(runSelectedButton);
    await waitFor(() => {
      assert(runCalls.length === 1, 'running selected symbols should invoke the handler');
    });
    assert(
      runCalls[0]?.length === 1 && runCalls[0]?.[0] === 'AAPL',
      'run handler should receive the selected symbol in uppercase'
    );
  } finally {
    cleanup();
    container.remove();
  }
})();

await (async () => {
  const user = userEvent.setup({ document: window.document });
  const runCalls: string[][] = [];

  const { container } = renderWithStore(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt="2024-06-14T10:05:00.000Z"
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      childRunStatusMap={{}}
      childRunErrorMap={{}}
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onRunChildStrategies={async (symbols) => {
        runCalls.push(symbols);
      }}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const view = within(container);
    const selectionItem = view.getByText('AAPL').closest('li');
    assert(selectionItem, 'should locate selection list item');
    const runButton = within(selectionItem!).getByRole('button', { name: '运行' });
    await user.click(runButton);
    await waitFor(() => {
      assert(runCalls.length === 1, 'clicking row run button should invoke handler');
    });
    assert(
      runCalls[0]?.length === 1 && runCalls[0]?.[0] === 'AAPL',
      'row run handler should receive the selected symbol in uppercase'
    );
  } finally {
    cleanup();
    container.remove();
  }
})();

(async () => {
  const user = userEvent.setup({ document: window.document });

  const { container } = renderWithStore(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      childRunStatusMap={{ AAPL: 'loading' }}
      childRunErrorMap={{}}
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onRunChildStrategies={async () => {}}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const view = within(container);
    const runSelectedButton = view.getByRole('button', { name: '运行所选子策略' }) as HTMLButtonElement;
    const checkbox = view.getByRole('checkbox', { name: 'AAPL' });
    await user.click(checkbox);
    await waitFor(() => {
      assert(runSelectedButton.disabled, 'run selected button should remain disabled when selection is pending');
      assert(runSelectedButton.textContent === '运行中…', 'run selected button should indicate pending state');
    });
  } finally {
    cleanup();
    container.remove();
  }
})();

(async () => {
  const { container } = renderWithStore(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      childRunStatusMap={{ AAPL: 'failed' }}
      childRunErrorMap={{ AAPL: '子策略触发失败' }}
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onRunChildStrategies={async () => {}}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const view = within(container);
    assert(
      view.getByText('子策略触发失败'),
      'should render child run error message when provided'
    );
  } finally {
    cleanup();
    container.remove();
  }
})();

await (async () => {
  const user = userEvent.setup({ document: window.document });
  let resolveSchedule: ((payload: ScannerScheduleUpdatePayload) => void) | null = null;
  const scheduleSaved = new Promise<ScannerScheduleUpdatePayload>((resolve) => {
    resolveSchedule = resolve;
  });

  const minimalSummary: StrategyDetailSummary = {
    id: 'sched-1',
    name: 'Scheduler'
  };

  const { container } = renderWithStore(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={minimalSummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async (payload) => {
        resolveSchedule?.(payload);
      }}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const view = within(container);
    const scheduleCard = view.getByText('Scanner 调度').closest('section');
    assert(scheduleCard, 'schedule card should exist');

    fireEvent.click(within(scheduleCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => {
      within(scheduleCard!).getByRole('combobox', { name: /执行频率/ });
    });

    const frequencyHelpButton = within(scheduleCard!).getByRole('button', { name: 'Toggle help for 执行频率' });
    assert(
      frequencyHelpButton.getAttribute('aria-haspopup') === 'dialog',
      'frequency help button should render in schedule edit mode'
    );

    const selectElements = within(scheduleCard!).getAllByRole('combobox');
    await user.selectOptions(selectElements[0]!, 'weekly');
    const timeInputElement = within(scheduleCard!)
      .getAllByLabelText(/触发时间/)
      .find((element) => element.tagName === 'INPUT') as HTMLInputElement | undefined;
    assert(timeInputElement, 'should locate trigger time input in schedule form');
    fireEvent.change(timeInputElement, { target: { value: '08:45' } });
    await user.selectOptions(selectElements[1]!, 'Etc/GMT+6');
    await user.click(within(scheduleCard!).getByRole('button', { name: '保存' }));

    const savedSchedule = await scheduleSaved;

    assert(
      JSON.stringify(savedSchedule) ===
        JSON.stringify({
          frequency: 'weekly',
          timeOfDay: '08:45',
          timezone: 'Etc/GMT+6',
          offsetSeconds: null,
          weekdays: null,
          dayOfMonth: null
        }),
      'schedule payload should match expected values'
    );
  } finally {
    cleanup();
    container.remove();
  }
})();

await (async () => {
  const user = userEvent.setup({ document: window.document });
  let resolveProfile: ((payload: ScannerProfileUpdatePayload) => void) | null = null;
  const profileSaved = new Promise<ScannerProfileUpdatePayload>((resolve) => {
    resolveProfile = resolve;
  });

  const { container } = renderWithStore(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async () => {}}
      onSaveProfile={async (payload) => {
        resolveProfile?.(payload);
      }}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const view = within(container);
    const profileCard = view.getByText('IB 订阅参数').closest('section');
    assert(profileCard, 'profile card should exist');

    await user.click(within(profileCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => {
      within(profileCard!).getByRole('button', { name: '保存' });
    });
    const editingProfileCard = profileCard as HTMLElement;

    const instrumentHelpButton = within(editingProfileCard).getByRole('button', { name: 'Toggle help for Instrument' });
    assert(
      instrumentHelpButton.getAttribute('aria-haspopup') === 'dialog',
      'instrument help button should render in profile edit mode'
    );

    const instrumentSelect = within(editingProfileCard!).getByRole('combobox', { name: /Instrument/ });
    const instrumentOptions = within(instrumentSelect)
      .getAllByRole('option')
      .map((option) => option.textContent ?? '');
    assert(
      instrumentOptions.includes('FUT') && instrumentOptions.includes('STK'),
      'instrument dropdown should include metadata options'
    );
    await user.selectOptions(instrumentSelect, 'FUT');
    const locationSelect = within(editingProfileCard!).getByRole('combobox', { name: /Location/ });
    const locationOptions = within(locationSelect)
      .getAllByRole('option')
      .map((option) => option.textContent ?? '');
    assert(
      locationOptions.includes('GLOBEX') && locationOptions.includes('NASDAQ'),
      'location dropdown should include metadata options'
    );
    await user.selectOptions(locationSelect, 'GLOBEX');
    const scanCodeSelect = within(editingProfileCard!).getByRole('combobox', { name: /Scan Code/ });
    const scanCodeOptions = within(scanCodeSelect)
      .getAllByRole('option')
      .map((option) => option.textContent ?? '');
    assert(
      scanCodeOptions.includes('HOT_BY_VOLUME') && scanCodeOptions.includes('TOP_PERC_GAIN'),
      'scan code dropdown should include metadata options'
    );
    await user.selectOptions(scanCodeSelect, 'HOT_BY_VOLUME');
    const rowsInput = within(editingProfileCard!).getByRole('spinbutton', { name: /Number of Rows/ });
    await user.clear(rowsInput);
    await user.type(rowsInput, '25');

    const minVolumeInput = within(editingProfileCard!)
      .getAllByLabelText(/最小成交量/)
      .find((element) => element.tagName === 'INPUT') as HTMLInputElement | undefined;
    assert(minVolumeInput, 'should locate minimum volume input in profile form');
    await user.clear(minVolumeInput as HTMLInputElement);
    await user.type(minVolumeInput as HTMLInputElement, '25000');

    const primaryCheckbox = within(editingProfileCard!).getByRole('checkbox', { name: /仅主交易所/ });
    assert((primaryCheckbox as HTMLInputElement).checked, 'structured checkbox should default to checked');
    await user.click(primaryCheckbox);
    assert(!(primaryCheckbox as HTMLInputElement).checked, 'structured checkbox should toggle off');

    const filterEditor = within(editingProfileCard!).getByRole('group', { name: '过滤条件' });
    const filterInputs = within(filterEditor).getAllByLabelText('过滤字段') as HTMLInputElement[];
    const firstFilterInput = filterInputs[0]!;
    const datalistId = firstFilterInput.getAttribute('list');
    assert(datalistId, 'filter combobox should expose datalist options');
    await user.clear(firstFilterInput);
    await user.type(firstFilterInput, 'sector');
    const datalist = editingProfileCard.querySelector(`#${datalistId}`);
    assert(
      datalist?.querySelector('option[value="sector"]'),
      'filter combobox should surface matching definition entries'
    );
    await user.clear(firstFilterInput);
    await user.type(firstFilterInput, 'change');
    await waitFor(() => {
      const optionList = within(filterEditor).getByRole('listbox');
      const optionLabels = within(optionList)
        .getAllByRole('option')
        .map((option) => option.textContent?.trim() ?? '');
      assert(
        optionLabels.includes('Change % Above'),
        'filter combobox should include change percentage suggestion'
      );
      assert(
        optionLabels.includes('After Hours Change % Above'),
        'filter combobox should include after-hours change percentage suggestion'
      );
    });
    assert(
      within(filterEditor).getByText('字段 marketCap 暂不受支持，请重新选择。'),
      'unsupported marketCap key should render inline guidance'
    );
    assert(
      within(filterEditor).getByText('字段 ranking 暂不受支持，请重新选择。'),
      'unsupported ranking key should render inline guidance'
    );
    await user.clear(firstFilterInput);
    await user.type(firstFilterInput, 'sector');
    const sectorValueSelects = within(filterEditor).getAllByRole('combobox', { name: '行业分类 选项' });
    const sectorValueSelect = sectorValueSelects[sectorValueSelects.length - 1]!;
    await user.selectOptions(sectorValueSelect, 'technology');
    assert(
      within(filterEditor).getByText(/行业分类（字段 sector）/),
      'selected definition should surface inline help text'
    );
    const filterRemoveButtons = within(filterEditor).getAllByRole('button', { name: '删除' });
    if (filterRemoveButtons.length > 1) {
      await user.click(filterRemoveButtons[filterRemoveButtons.length - 1]!);
    }
    await user.click(within(filterEditor).getByRole('button', { name: '添加过滤条件' }));
    assert(
      within(filterEditor).getByText('请输入至少 3 个字符检索过滤字段。'),
      'new ad-hoc filter row should prompt for combobox search guidance'
    );

    await user.click(within(editingProfileCard!).getByRole('button', { name: '保存' }));

    const savedProfile = await profileSaved;

    assert(
      JSON.stringify(savedProfile) ===
        JSON.stringify({
          instrument: 'FUT',
          location: 'GLOBEX',
          scanCode: 'HOT_BY_VOLUME',
          numberOfRows: 25,
          filters: {
            minVolume: 25000,
            onlyPrimary: false,
            sector: 'technology'
          }
        }),
      'profile payload should match expected values'
    );
  } finally {
    cleanup();
    container.remove();
  }
})();

await (async () => {
  const user = userEvent.setup({ document: window.document });
  let resolveChild: ((payload: ScannerChildConfigUpdatePayload) => void) | null = null;
  const childSaved = new Promise<ScannerChildConfigUpdatePayload>((resolve) => {
    resolveChild = resolve;
  });

  const { container } = render(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async (payload) => {
        resolveChild?.(payload);
      }}
    />
  );

  try {
    const view = within(container);
    const childCard = view.getByText('子策略').closest('section');
    assert(childCard, 'child card should exist');

    await user.click(within(childCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => {
      within(childCard!).getByRole('button', { name: '保存' });
    });

    const childStrategyHelpButton = within(childCard!).getByRole('button', { name: 'Toggle help for 子策略' });
    assert(
      childStrategyHelpButton.getAttribute('aria-haspopup') === 'dialog',
      'child strategy help button should render in child card edit mode'
    );

    const templateSelect = within(childCard!).getByRole('combobox', { name: /子策略/ });
    await user.selectOptions(templateSelect, 'momentum-child');

    const maxChildrenInput = within(childCard!).getByRole('spinbutton', { name: /最大子策略数/ });
    fireEvent.change(maxChildrenInput, { target: { value: '5' } });

    const selectionDisplay = within(childCard!).getByTestId('child-selection-limit-display');
    assert(
      selectionDisplay.textContent?.trim() === '5',
      'selection limit display should mirror max children input'
    );

    const parameterKeyInputs = within(childCard!).getAllByPlaceholderText('参数名');
    const parameterValueInputs = within(childCard!).getAllByPlaceholderText('参数值');
    const firstKeyInput = parameterKeyInputs[0] as HTMLInputElement;
    const firstValueInput = parameterValueInputs[0] as HTMLInputElement;
    assert(firstKeyInput.value === 'window', 'prefilled parameter key should be window');
    assert(firstValueInput.value === '5', 'prefilled parameter value should match template default');
    await user.clear(firstValueInput);
    await user.type(firstValueInput, '8');

    await user.click(within(childCard!).getByRole('button', { name: '添加参数' }));
    const newParamKeys = within(childCard!).getAllByPlaceholderText('参数名');
    const newParamValues = within(childCard!).getAllByPlaceholderText('参数值');
    await user.clear(newParamKeys[newParamKeys.length - 1]!);
    await user.type(newParamKeys[newParamKeys.length - 1]!, 'timeframe');
    await user.clear(newParamValues[newParamValues.length - 1]!);
    await user.type(newParamValues[newParamValues.length - 1]!, '1d');

    await user.click(within(childCard!).getByRole('button', { name: '保存' }));

    const savedChild = await childSaved;

    assert(
      JSON.stringify(savedChild) ===
        JSON.stringify({
          childStrategyType: 'momentum-child',
          maxChildren: 5,
          selectionLimit: 5,
          parameters: { window: '8', timeframe: '1d' }
        }),
      'child payload should match expected values'
    );
  } finally {
    cleanup();
    container.remove();
  }
})();

await (async () => {
  const user = userEvent.setup({ document: window.document });

  const { container } = render(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const view = within(container);
    const childCard = view.getByText('子策略').closest('section');
    assert(childCard, 'child card should exist when verifying template options');

    await user.click(within(childCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(childCard!).getByRole('button', { name: '保存' }));

    const templateSelect = within(childCard!).getByRole('combobox', { name: /子策略/ }) as HTMLSelectElement;
    const optionLabels = Array.from(templateSelect.querySelectorAll('option')).map((option) =>
      option.textContent?.trim()
    );
    assert(optionLabels.includes('请选择子策略'), 'dropdown should include placeholder option');
    assert(optionLabels.includes('Swing Child'), 'dropdown should include swing template');
    assert(optionLabels.includes('Momentum Child'), 'dropdown should include momentum template');
    assert(!optionLabels.some((label) => label === 'Scanner Internal'), 'internal templates should be filtered');
    assert(!optionLabels.some((label) => label?.includes('自定义')), 'custom templates should be filtered');
  } finally {
    cleanup();
    container.remove();
  }
})();

await (async () => {
  const user = userEvent.setup({ document: window.document });

  const { container } = renderWithStore(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const view = within(container);

    const scheduleCard = view.getByText('Scanner 调度').closest('section');
    assert(scheduleCard, 'schedule card should exist when testing help dialogs');
    await user.click(within(scheduleCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(scheduleCard!).getByRole('button', { name: '保存' }));
    const frequencyHelpButton = within(scheduleCard!).getByRole('button', {
      name: 'Toggle help for 执行频率'
    }) as HTMLButtonElement;
    const frequencyHelpText = SCANNER_FIELD_HELP['schedule.frequency'];
    assert(frequencyHelpText, 'frequency help text should be defined in registry');
    await assertHelpPopoverBehavior(
      user,
      view,
      frequencyHelpButton,
      '执行频率',
      frequencyHelpText
    );

    const profileCard = view.getByText('IB 订阅参数').closest('section');
    assert(profileCard, 'profile card should exist when testing help dialogs');
    await user.click(within(profileCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(profileCard!).getByRole('button', { name: '保存' }));
    const instrumentHelpButton = within(profileCard!).getByRole('button', {
      name: 'Toggle help for Instrument'
    }) as HTMLButtonElement;
    const instrumentHelpText = SCANNER_FIELD_HELP['profile.instrument'];
    assert(instrumentHelpText, 'instrument help text should be defined in registry');
    await assertHelpPopoverBehavior(
      user,
      view,
      instrumentHelpButton,
      'Instrument',
      instrumentHelpText
    );

    const childCard = view.getByText('子策略').closest('section');
    assert(childCard, 'child card should exist when testing help dialogs');
    await user.click(within(childCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(childCard!).getByRole('button', { name: '保存' }));
    const childHelpButton = within(childCard!).getByRole('button', {
      name: 'Toggle help for 子策略'
    }) as HTMLButtonElement;
    const childHelpText = SCANNER_FIELD_HELP['child.childStrategyType'];
    assert(childHelpText, 'child strategy help text should be defined in registry');
    await assertHelpPopoverBehavior(
      user,
      view,
      childHelpButton,
      '子策略',
      childHelpText
    );
  } finally {
    cleanup();
    container.remove();
  }
})();

await (async () => {
  const user = userEvent.setup({ document: window.document });
  let scheduleCalls = 0;
  let profileCalls = 0;
  let childCalls = 0;

  const { container } = render(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async () => {
        scheduleCalls += 1;
      }}
      onSaveProfile={async () => {
        profileCalls += 1;
      }}
      onSaveChildConfig={async () => {
        childCalls += 1;
      }}
    />
  );

  try {
    const view = within(container);

    const scheduleCard = view.getByText('Scanner 调度').closest('section');
    assert(scheduleCard, 'schedule card should exist for validation checks');
    await user.click(within(scheduleCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(scheduleCard!).getByRole('button', { name: '保存' }));
    const frequencyInput = within(scheduleCard!).getByPlaceholderText('例如：daily') as HTMLInputElement;
    await user.clear(frequencyInput);
    await user.click(within(scheduleCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      within(scheduleCard!).getByText('请填写执行频率');
    });
    assert(scheduleCalls === 0, 'schedule save should not occur when frequency is missing');

    await user.type(frequencyInput, 'weekly');
    const timeInput = within(scheduleCard!)
      .getAllByLabelText(/触发时间/)
      .find((element) => element.tagName === 'INPUT') as HTMLInputElement | undefined;
    assert(timeInput, 'trigger time input should be available for validation checks');
    fireEvent.change(timeInput, { target: { value: 'invalid-time' } });
    await user.click(within(scheduleCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      within(scheduleCard!).getByText('时间格式应为 HH:MM');
    });
    assert(scheduleCalls === 0, 'schedule save should not occur when time is invalid');

    fireEvent.change(timeInput, { target: { value: '08:30' } });
    const offsetInput = within(scheduleCard!)
      .getAllByLabelText(/偏移（秒）/)
      .find((element) => element.tagName === 'INPUT') as HTMLInputElement | undefined;
    assert(offsetInput, 'offset input should be available for validation checks');
    fireEvent.change(offsetInput, { target: { value: '3.5' } });
    await user.click(within(scheduleCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      within(scheduleCard!).getByText('偏移需为整数');
    });
    assert(scheduleCalls === 0, 'schedule save should not occur when offset is invalid');

    fireEvent.change(offsetInput, { target: { value: '30' } });
    const dayInput = within(scheduleCard!)
      .getAllByLabelText(/月度日/)
      .find((element) => element.tagName === 'INPUT') as HTMLInputElement | undefined;
    assert(dayInput, 'day-of-month input should be available for validation checks');
    fireEvent.change(dayInput, { target: { value: '64' } });
    await user.click(within(scheduleCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      within(scheduleCard!).getByText('月度日需在 1~31 之间');
    });
    assert(scheduleCalls === 0, 'schedule save should not occur when day-of-month is invalid');

    fireEvent.change(dayInput, { target: { value: '12' } });
    await user.click(within(scheduleCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      assert(scheduleCalls === 1, 'schedule save should succeed after fixing validation errors');
    });

    const profileCard = view.getByText('IB 订阅参数').closest('section');
    assert(profileCard, 'profile card should exist for validation checks');
    await user.click(within(profileCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(profileCard!).getByRole('button', { name: '保存' }));
    const instrumentInput = within(profileCard!).getByRole('textbox', { name: /Instrument/ });
    await user.clear(instrumentInput);
    await user.click(within(profileCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      within(profileCard!).getByText('Instrument 字段必填');
    });
    assert(profileCalls === 0, 'profile save should not occur when instrument missing');

    await user.type(instrumentInput, 'FUT');
    const rowsInput = within(profileCard!).getByRole('spinbutton', { name: 'Number of Rows' });
    fireEvent.change(rowsInput, { target: { value: '-5' } });
    await user.click(within(profileCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      within(profileCard!).getByText('Number of Rows 需为正整数');
    });
    assert(profileCalls === 0, 'profile save should not occur when number of rows invalid');

    fireEvent.change(rowsInput, { target: { value: '25' } });
    const profileFilterEditor = within(profileCard!).getByRole('group', { name: '过滤条件' });
    const profileFilterInputs = within(profileFilterEditor).getAllByLabelText('过滤字段') as HTMLInputElement[];
    const profileFilterRemoveButtons = within(profileFilterEditor).getAllByRole('button', { name: '删除' });
    if (profileFilterRemoveButtons.length > 1) {
      await user.click(profileFilterRemoveButtons[profileFilterRemoveButtons.length - 1]!);
    }
    await user.clear(profileFilterInputs[0]!);
    await user.type(profileFilterInputs[0]!, 'sector');
    const profileSectorSelect = within(profileFilterEditor).getByRole('combobox', { name: '行业分类 选项' });
    await user.click(within(profileCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      within(profileCard!).getByText('行业分类 需填写值');
    });
    assert(profileCalls === 0, 'profile save should not occur when filter value missing');

    await user.selectOptions(profileSectorSelect, 'technology');
    await user.click(within(profileCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      assert(profileCalls === 1, 'profile save should occur once validation passes');
    });

    const childCard = view.getByText('子策略').closest('section');
    assert(childCard, 'child card should exist for validation checks');
    await user.click(within(childCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(childCard!).getByRole('button', { name: '保存' }));
    const templateSelect = within(childCard!).getByRole('combobox', { name: /子策略/ });
    await user.selectOptions(templateSelect, '');
    await user.click(within(childCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      within(childCard!).getByText('子策略必选');
    });
    assert(childCalls === 0, 'child config save should not occur without template identifier');

    await user.selectOptions(templateSelect, 'momentum-child');
    const maxInput = within(childCard!)
      .getAllByLabelText(/最大子策略数/)
      .find((element) => element.tagName === 'INPUT') as HTMLInputElement | undefined;
    assert(maxInput, 'max children input should be available for validation checks');
    fireEvent.change(maxInput, { target: { value: '0' } });
    await user.click(within(childCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      within(childCard!).getByText('最大子策略数需为正整数');
    });
    assert(childCalls === 0, 'child config save should not occur when max children invalid');

    fireEvent.change(maxInput, { target: { value: '10' } });
    const parameterValues = within(childCard!).getAllByPlaceholderText('参数值');
    await user.clear(parameterValues[0]!);
    await user.click(within(childCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      within(childCard!).getByText('参数项需同时填写键和值');
    });
    assert(childCalls === 0, 'child config save should not occur when parameter pair incomplete');

    fireEvent.change(parameterValues[0]!, { target: { value: '0.75' } });
    await user.click(within(childCard!).getByRole('button', { name: '保存' }));
    await waitFor(() => {
      assert(childCalls === 1, 'child config save should occur once validation passes');
    });
  } finally {
    cleanup();
    container.remove();
  }
})();

await (async () => {
  const user = userEvent.setup({ document: window.document });

  const { container } = render(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const view = within(container);

    const scheduleCard = view.getByText('Scanner 调度').closest('section');
    assert(scheduleCard, 'schedule card should exist when testing cancel resets');
    await user.click(within(scheduleCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(scheduleCard!).getByRole('button', { name: '保存' }));
    const scheduleFrequency = within(scheduleCard!).getByPlaceholderText('例如：daily') as HTMLInputElement;
    await user.clear(scheduleFrequency);
    await user.type(scheduleFrequency, 'weekly');
    const scheduleTimezone = within(scheduleCard!).getByPlaceholderText('例如：America/New_York') as HTMLInputElement;
    await user.clear(scheduleTimezone);
    await user.type(scheduleTimezone, 'America/Chicago');
    const scheduleDay = within(scheduleCard!)
      .getAllByLabelText(/月度日/)
      .find((element) => element.tagName === 'INPUT') as HTMLInputElement | undefined;
    assert(scheduleDay, 'day-of-month input should exist when testing cancel resets');
    fireEvent.change(scheduleDay, { target: { value: '12' } });
    await user.click(within(scheduleCard!).getByRole('button', { name: '取消' }));
    await waitFor(() => within(scheduleCard!).getByRole('button', { name: '编辑' }));
    view.getByText('每天');
    view.getByText('09:30');
    view.getByText('America/New_York');
    await user.click(within(scheduleCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(scheduleCard!).getByRole('button', { name: '保存' }));
    assert(
      (within(scheduleCard!).getByPlaceholderText('例如：daily') as HTMLInputElement).value === 'daily',
      'schedule frequency should reset after cancel'
    );
    assert(
      (within(scheduleCard!).getByPlaceholderText('例如：America/New_York') as HTMLInputElement).value ===
        'America/New_York',
      'schedule timezone should reset after cancel'
    );
    const reopenedScheduleDay = within(scheduleCard!)
      .getAllByLabelText(/月度日/)
      .find((element) => element.tagName === 'INPUT') as HTMLInputElement | undefined;
    assert(reopenedScheduleDay, 'schedule day-of-month input should exist after reopening');
    assert(reopenedScheduleDay.value === '15', 'schedule day-of-month should reset after cancel');
    await user.click(within(scheduleCard!).getByRole('button', { name: '取消' }));

    const profileCard = view.getByText('IB 订阅参数').closest('section');
    assert(profileCard, 'profile card should exist when testing cancel resets');
    await user.click(within(profileCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(profileCard!).getByRole('button', { name: '保存' }));
    const instrumentInput = within(profileCard!).getByRole('textbox', { name: /Instrument/ }) as HTMLInputElement;
    await user.clear(instrumentInput);
    await user.type(instrumentInput, 'FUT');
    const locationInput = within(profileCard!).getByRole('textbox', { name: /Location/ }) as HTMLInputElement;
    await user.clear(locationInput);
    await user.type(locationInput, 'GLOBEX');
    await user.click(within(profileCard!).getByRole('button', { name: '取消' }));
    await waitFor(() => within(profileCard!).getByRole('button', { name: '编辑' }));
    view.getByText('STK');
    view.getByText('SMART');
    await user.click(within(profileCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(profileCard!).getByRole('button', { name: '保存' }));
    assert(
      (within(profileCard!).getByRole('textbox', { name: /Instrument/ }) as HTMLInputElement).value === 'STK',
      'profile instrument should reset after cancel'
    );
    assert(
      (within(profileCard!).getByRole('textbox', { name: /Location/ }) as HTMLInputElement).value === 'SMART',
      'profile location should reset after cancel'
    );
    await user.click(within(profileCard!).getByRole('button', { name: '取消' }));

    const childCard = view.getByText('子策略').closest('section');
    assert(childCard, 'child card should exist when testing cancel resets');
    await user.click(within(childCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(childCard!).getByRole('button', { name: '保存' }));
    const childTemplate = within(childCard!).getByRole('combobox', { name: /子策略/ }) as HTMLSelectElement;
    await user.selectOptions(childTemplate, 'momentum-child');
    const childMax = within(childCard!)
      .getAllByLabelText(/最大子策略数/)
      .find((element) => element.tagName === 'INPUT') as HTMLInputElement | undefined;
    assert(childMax, 'child max input should exist when testing cancel resets');
    fireEvent.change(childMax, { target: { value: '10' } });
    const childParamValues = within(childCard!).getAllByPlaceholderText('参数值');
    fireEvent.change(childParamValues[0]!, { target: { value: '0.8' } });
    await user.click(within(childCard!).getByRole('button', { name: '取消' }));
    await waitFor(() => within(childCard!).getByRole('button', { name: '编辑' }));
    view.getByText('Swing Child');
    view.getByText('8');
    await user.click(within(childCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(childCard!).getByRole('button', { name: '保存' }));
    assert(
      (within(childCard!).getByRole('combobox', { name: /子策略/ }) as HTMLSelectElement).value === 'swing-child',
      'child template identifier should reset after cancel'
    );
    const reopenedChildMax = within(childCard!)
      .getAllByLabelText(/最大子策略数/)
      .find((element) => element.tagName === 'INPUT') as HTMLInputElement | undefined;
    assert(reopenedChildMax, 'child max input should exist after reopening');
    assert(reopenedChildMax.value === '8', 'child max children should reset after cancel');
  } finally {
    cleanup();
    container.remove();
  }
})();

await (async () => {
  const user = userEvent.setup({ document: window.document });
  const { container, rerender } = render(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="success"
      profileStatus="error"
      profileError="配置错误"
      childStatus="error"
      childError="模板错误"
      templates={baseTemplates}
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const view = within(container);
    assert(view.getByText('保存成功'), 'schedule success badge should render when status success');
    const errorAlerts = view.getAllByRole('alert');
    assert(errorAlerts.length >= 2, 'error banners should render when profile/child status error');

    rerender(
      <ScannerSummarySection
        strategy={baseStrategy}
        summary={baseSummary}
        runtime={baseRuntime}
        refreshedAt={null}
        streamingEnabled={false}
        controlsDisabled={false}
        controlsDisabledReason={null}
        scheduleStatus="error"
        scheduleError="保存扫描调度失败"
        profileStatus="success"
        childStatus="success"
        templates={baseTemplates}
        onRunScan={() => {}}
        onToggleStreaming={() => {}}
        onSaveSchedule={async () => {}}
        onSaveProfile={async () => {}}
        onSaveChildConfig={async () => {}}
      />
    );

    await waitFor(() => {
      view.getByText('保存扫描调度失败');
    });

    const scheduleCard = view.getByText('Scanner 调度').closest('section');
    assert(scheduleCard, 'schedule card should exist when checking pending states');
    await user.click(within(scheduleCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(scheduleCard!).getByRole('button', { name: '保存' }));

    rerender(
      <ScannerSummarySection
        strategy={baseStrategy}
        summary={baseSummary}
        runtime={baseRuntime}
        refreshedAt={null}
        streamingEnabled={false}
        controlsDisabled={false}
        controlsDisabledReason={null}
        scheduleStatus="pending"
        profileStatus="idle"
        childStatus="idle"
        templates={baseTemplates}
        onRunScan={() => {}}
        onToggleStreaming={() => {}}
        onSaveSchedule={async () => {}}
        onSaveProfile={async () => {}}
        onSaveChildConfig={async () => {}}
      />
    );

    await waitFor(() => {
      within(scheduleCard!).getByRole('button', { name: '保存中…' });
    });
    const scheduleCancel = within(scheduleCard!).getByRole('button', { name: '取消' }) as HTMLButtonElement;
    assert(scheduleCancel.disabled, 'schedule cancel button should be disabled while pending');

    rerender(
      <ScannerSummarySection
        strategy={baseStrategy}
        summary={baseSummary}
        runtime={baseRuntime}
        refreshedAt={null}
        streamingEnabled={false}
        controlsDisabled={false}
        controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="pending"
      childStatus="idle"
      templates={baseTemplates}
      onRunScan={() => {}}
        onToggleStreaming={() => {}}
        onSaveSchedule={async () => {}}
        onSaveProfile={async () => {}}
        onSaveChildConfig={async () => {}}
      />
    );

    const profileCard = view.getByText('IB 订阅参数').closest('section');
    assert(profileCard, 'profile card should exist when checking pending states');
    await user.click(within(profileCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(profileCard!).getByRole('button', { name: '保存' }));

    rerender(
      <ScannerSummarySection
        strategy={baseStrategy}
        summary={baseSummary}
        runtime={baseRuntime}
        refreshedAt={null}
        streamingEnabled={false}
        controlsDisabled={false}
        controlsDisabledReason={null}
        scheduleStatus="idle"
        profileStatus="pending"
        childStatus="idle"
        templates={baseTemplates}
        onRunScan={() => {}}
        onToggleStreaming={() => {}}
        onSaveSchedule={async () => {}}
        onSaveProfile={async () => {}}
        onSaveChildConfig={async () => {}}
      />
    );

    await waitFor(() => {
      within(profileCard!).getByRole('button', { name: '保存中…' });
    });
    const profileCancel = within(profileCard!).getByRole('button', { name: '取消' }) as HTMLButtonElement;
    assert(profileCancel.disabled, 'profile cancel button should be disabled while pending');

    rerender(
      <ScannerSummarySection
        strategy={baseStrategy}
        summary={baseSummary}
        runtime={baseRuntime}
        refreshedAt={null}
        streamingEnabled={false}
        controlsDisabled={false}
        controlsDisabledReason={null}
        scheduleStatus="idle"
        profileStatus="idle"
        childStatus="pending"
        templates={baseTemplates}
        onRunScan={() => {}}
        onToggleStreaming={() => {}}
        onSaveSchedule={async () => {}}
        onSaveProfile={async () => {}}
        onSaveChildConfig={async () => {}}
      />
    );

    const childCard = view.getByText('子策略').closest('section');
    assert(childCard, 'child card should exist when checking pending states');
    await user.click(within(childCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => within(childCard!).getByRole('button', { name: '保存' }));

    rerender(
      <ScannerSummarySection
        strategy={baseStrategy}
        summary={baseSummary}
        runtime={baseRuntime}
        refreshedAt={null}
        streamingEnabled={false}
        controlsDisabled={false}
        controlsDisabledReason={null}
        scheduleStatus="idle"
        profileStatus="idle"
        childStatus="pending"
        templates={baseTemplates}
        onRunScan={() => {}}
        onToggleStreaming={() => {}}
        onSaveSchedule={async () => {}}
        onSaveProfile={async () => {}}
        onSaveChildConfig={async () => {}}
      />
    );

    await waitFor(() => {
      within(childCard!).getByRole('button', { name: '保存中…' });
    });
    const childCancel = within(childCard!).getByRole('button', { name: '取消' }) as HTMLButtonElement;
    assert(childCancel.disabled, 'child cancel button should be disabled while pending');
  } finally {
    cleanup();
    container.remove();
  }
})();
