import React from 'react';
import { JSDOM } from 'jsdom';
import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import ScannerSummarySection from './ScannerSummarySection';
import type { StrategyDetailSummary, StrategyItem, ScannerRuntimeState } from '@features/dashboard/types';
import type {
  ScannerChildConfigUpdatePayload,
  ScannerProfileUpdatePayload,
  ScannerScheduleUpdatePayload
} from '@services/strategyApi';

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

type Assertion = (condition: unknown, message: string) => asserts condition;

const assert: Assertion = (condition, message) => {
  if (!condition) {
    throw new Error(message);
  }
};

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
    filters: { marketCap: '>1B' },
    ranking: 'Volume'
  },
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
    {
      symbol: 'AAPL',
      rank: 1,
      score: 98,
      details: { sector: 'Tech', rating: 'A+' }
    },
    {
      symbol: 'MSFT',
      rank: 2,
      score: 92,
      details: { sector: 'Tech', rating: 'A' }
    }
  ],
  schedule_interval: '15m',
  schedule_timezone: 'America/New_York'
};

(async () => {
  const user = userEvent.setup({ document: window.document });
  const runCalls: number[] = [];
  const toggleCalls: boolean[] = [];

  const { container } = render(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt="2024-06-14T10:05:00.000Z"
      streamingEnabled={true}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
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
    assert(screen.getByText('Scanner 调度'), 'should render schedule card header');
    assert(screen.getByText('DAILY'), 'should render uppercased frequency');
    assert(screen.getByText('09:30'), 'should render schedule time of day');
    assert(screen.getByText('America/New_York'), 'should render schedule timezone');
    assert(screen.getByText('偏移（秒）'), 'should render offset label');
    assert(screen.getByText('60'), 'should render numeric offset value');
    assert(screen.getByText('周二、周四、周六'), 'should render mapped weekdays');
    assert(screen.getByText('每月 15 日'), 'should render day of month hint');

    assert(screen.getByText('IB 订阅参数'), 'should render profile card header');
    assert(screen.getByText('STK'), 'should render instrument value');
    assert(screen.getByText('NASDAQ'), 'should render location');
    assert(screen.getByText('TOP_PERC_GAIN'), 'should render scan code');
    assert(screen.getByText('50'), 'should render number of rows');
    assert(screen.getByText('marketCap'), 'should render filter key');
    assert(screen.getByText('>1B'), 'should render filter value');
    assert(screen.getByText('ranking'), 'should render additional filter key');
    assert(screen.getByText('Volume'), 'should render additional filter value');

    assert(screen.getByText('子策略模板'), 'should render child template card header');
    assert(screen.getByText('swing-child'), 'should render child strategy type');
    assert(screen.getByText('8'), 'should render max child count');
    assert(screen.getByText('12'), 'should render selection limit');
    assert(screen.getByText('threshold'), 'should render child parameter key');
    assert(screen.getByText('0.5'), 'should render child parameter value');
    assert(screen.getByText('leverage'), 'should render second parameter key');
    assert(screen.getByText('2'), 'should render second parameter value');

    assert(screen.getByText('最新扫描'), 'should render latest scan header');
    assert(screen.getByText('父策略：running'), 'should render parent strategy status');
    assert(screen.getByText('状态：ready'), 'should render runtime status');
    assert(screen.getByText('触发原因：manual'), 'should render trigger reason');
    assert(screen.getByText((content) => content.includes('刷新：')), 'should render refreshed timestamp');
    assert(screen.getByText('上次运行'), 'should render last run label');
    assert(screen.getByText('候选数量'), 'should render candidates label');
    assert(screen.getByText('备注：手动执行'), 'should render manual note');
    assert(screen.getByText('Score：98'), 'should render score details');
    assert(screen.getByText('sector: Tech · rating: A+'), 'should render selection details');
    assert(screen.getByText('Stop Streaming'), 'should render stop streaming label when enabled');

    const runButton = screen.getByRole('button', { name: 'Run Scan' });
    await user.click(runButton);
    assert(runCalls.length === 1, 'run scan handler should be invoked');

    const toggleButton = screen.getByRole('button', { name: 'Stop Streaming' });
    await user.click(toggleButton);
    assert(toggleCalls.length === 1 && toggleCalls[0] === false, 'toggle handler should receive inverted state');
  } finally {
    cleanup();
    container.remove();
  }
})();

(async () => {
  const user = userEvent.setup({ document: window.document });
  let savedSchedule: ScannerScheduleUpdatePayload | null = null;

  const scheduleOnlySummary: StrategyDetailSummary = {
    id: 'sched-1',
    name: 'Scheduler'
  };

  const { container } = render(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={scheduleOnlySummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="idle"
      profileStatus="idle"
      childStatus="idle"
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async (payload) => {
        savedSchedule = payload;
      }}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const scheduleCard = screen.getByText('Scanner 调度').closest('section');
    assert(scheduleCard, 'schedule card should exist');
    const editButton = within(scheduleCard!).getByRole('button', { name: '编辑' });
    await user.click(editButton);

    const frequencyInput = within(scheduleCard!).getByLabelText('执行频率');
    await user.clear(frequencyInput);
    const saveButton = within(scheduleCard!).getByRole('button', { name: '保存' });
    await user.click(saveButton);
    assert(screen.getByText('请填写执行频率'), 'validation message should appear');

    await user.type(frequencyInput, 'weekly');
    const timeInput = within(scheduleCard!).getByLabelText('触发时间');
    await user.clear(timeInput);
    await user.type(timeInput, '08:45');
    const timezoneInput = within(scheduleCard!).getByLabelText('时区');
    await user.clear(timezoneInput);
    await user.type(timezoneInput, 'America/Chicago');
    const offsetInput = within(scheduleCard!).getByLabelText('偏移（秒）');
    await user.clear(offsetInput);
    await user.type(offsetInput, '30');
    const dayInput = within(scheduleCard!).getByLabelText('月度日');
    await user.clear(dayInput);
    await user.type(dayInput, '12');
    const mondayCheckbox = within(scheduleCard!).getByLabelText('周一');
    const fridayCheckbox = within(scheduleCard!).getByLabelText('周五');
    await user.click(mondayCheckbox);
    await user.click(fridayCheckbox);

    await user.click(saveButton);
    assert(savedSchedule !== null, 'schedule payload should be captured');
    assert(!screen.queryByText('请填写执行频率'), 'validation message should be cleared');
    assert(!screen.queryByLabelText('执行频率'), 'schedule editor should close after save');

    assert(
      JSON.stringify(savedSchedule) ===
        JSON.stringify({
          frequency: 'weekly',
          timeOfDay: '08:45',
          timezone: 'America/Chicago',
          offsetSeconds: 30,
          weekdays: [0, 4],
          dayOfMonth: 12
        }),
      'schedule payload should match expected values'
    );
  } finally {
    cleanup();
    container.remove();
  }
})();

(async () => {
  const user = userEvent.setup({ document: window.document });
  let savedProfile: ScannerProfileUpdatePayload | null = null;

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
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async () => {}}
      onSaveProfile={async (payload) => {
        savedProfile = payload;
      }}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    const profileCard = screen.getByText('IB 订阅参数').closest('section');
    assert(profileCard, 'profile card should exist');
    await user.click(within(profileCard!).getByRole('button', { name: '编辑' }));

    const instrumentInput = within(profileCard!).getByLabelText('Instrument');
    await user.clear(instrumentInput);
    await user.type(instrumentInput, 'FUT');
    const locationInput = within(profileCard!).getByLabelText('Location');
    await user.clear(locationInput);
    await user.type(locationInput, 'GLOBEX');
    const scanCodeInput = within(profileCard!).getByLabelText('Scan Code');
    await user.clear(scanCodeInput);
    await user.type(scanCodeInput, 'HOT_BY_VOLUME');
    const rowsInput = within(profileCard!).getByLabelText('Number of Rows');
    await user.clear(rowsInput);
    await user.type(rowsInput, '25');

    const filterRows = within(profileCard!).getAllByRole('textbox', { name: '键' });
    assert(filterRows.length >= 1, 'at least one filter row should exist');
    await user.clear(filterRows[0]!);
    await user.type(filterRows[0]!, 'market-cap');
    const filterValueInputs = within(profileCard!).getAllByRole('textbox', { name: '值' });
    await user.clear(filterValueInputs[0]!);
    await user.type(filterValueInputs[0]!, 'over-1B');

    const removeButtons = within(profileCard!).getAllByRole('button', { name: '删除' });
    assert(removeButtons.length >= 2, 'second filter row should exist');
    await user.click(removeButtons[1]!);

    await user.click(within(profileCard!).getByRole('button', { name: '添加过滤条件' }));
    const newKeyInput = within(profileCard!).getAllByRole('textbox', { name: '键' }).at(-1);
    const newValueInput = within(profileCard!).getAllByRole('textbox', { name: '值' }).at(-1);
    assert(newKeyInput && newValueInput, 'new filter row should exist');
    await user.type(newKeyInput!, 'sector');
    await user.type(newValueInput!, 'technology');

    await user.click(within(profileCard!).getByRole('button', { name: '保存' }));

    assert(savedProfile !== null, 'profile payload should be captured');
    assert(
      JSON.stringify(savedProfile) ===
        JSON.stringify({
          instrument: 'FUT',
          location: 'GLOBEX',
          scanCode: 'HOT_BY_VOLUME',
          numberOfRows: 25,
          filters: { 'market-cap': 'over-1B', sector: 'technology' }
        }),
      'profile payload should match expected values'
    );
  } finally {
    cleanup();
    container.remove();
  }
})();

(async () => {
  const user = userEvent.setup({ document: window.document });
  let savedChild: ScannerChildConfigUpdatePayload | null = null;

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
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async (payload) => {
        savedChild = payload;
      }}
    />
  );

  try {
    const childCard = screen.getByText('子策略模板').closest('section');
    assert(childCard, 'child card should exist');
    await user.click(within(childCard!).getByRole('button', { name: '编辑' }));

    const typeInput = within(childCard!).getByLabelText('模板标识');
    await user.clear(typeInput);
    await user.type(typeInput, 'momentum-child');
    const maxInput = within(childCard!).getByLabelText('最大子策略数');
    await user.clear(maxInput);
    await user.type(maxInput, '5');
    const limitInput = within(childCard!).getByLabelText('选择阈值');
    await user.clear(limitInput);
    await user.type(limitInput, '10');

    const parameterKeyInputs = within(childCard!).getAllByRole('textbox', { name: '参数名' });
    const parameterValueInputs = within(childCard!).getAllByRole('textbox', { name: '参数值' });
    assert(parameterKeyInputs.length >= 2, 'should have initial parameter rows');
    await user.clear(parameterValueInputs[0]!);
    await user.type(parameterValueInputs[0]!, '0.75');
    await user.click(within(childCard!).getAllByRole('button', { name: '删除' })[1]!);

    await user.click(within(childCard!).getByRole('button', { name: '添加参数' }));
    const newParamKey = within(childCard!).getAllByRole('textbox', { name: '参数名' }).at(-1);
    const newParamValue = within(childCard!).getAllByRole('textbox', { name: '参数值' }).at(-1);
    assert(newParamKey && newParamValue, 'new parameter row should exist');
    await user.type(newParamKey!, 'timeframe');
    await user.type(newParamValue!, '1d');

    await user.click(within(childCard!).getByRole('button', { name: '保存' }));

    assert(savedChild !== null, 'child payload should be captured');
    assert(
      JSON.stringify(savedChild) ===
        JSON.stringify({
          childStrategyType: 'momentum-child',
          maxChildren: 5,
          selectionLimit: 10,
          parameters: { threshold: '0.75', timeframe: '1d' }
        }),
      'child payload should match expected values'
    );
  } finally {
    cleanup();
    container.remove();
  }
})();

(() => {
  const { container } = render(
    <ScannerSummarySection
      strategy={baseStrategy}
      summary={baseSummary}
      runtime={baseRuntime}
      refreshedAt={null}
      streamingEnabled={false}
      controlsDisabled={false}
      controlsDisabledReason={null}
      scheduleStatus="succeeded"
      profileStatus="failed"
      profileError="配置错误"
      childStatus="failed"
      childError="模板错误"
      onRunScan={() => {}}
      onToggleStreaming={() => {}}
      onSaveSchedule={async () => {}}
      onSaveProfile={async () => {}}
      onSaveChildConfig={async () => {}}
    />
  );

  try {
    assert(screen.getByText('保存成功'), 'should show success message for schedule');
    assert(screen.getByText('配置错误'), 'should show profile error message');
    assert(screen.getByText('模板错误'), 'should show child error message');
  } finally {
    cleanup();
    container.remove();
  }
})();
