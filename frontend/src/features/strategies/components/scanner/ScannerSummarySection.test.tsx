import React from 'react';
import { JSDOM } from 'jsdom';
import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import ScannerSummarySection from './ScannerSummarySection';
import type {
  ScannerChildConfigUpdatePayload,
  ScannerProfileUpdatePayload,
  ScannerScheduleUpdatePayload
} from '@services/strategyApi';
import type { ScannerRuntimeState, StrategyDetailSummary, StrategyItem } from '@features/dashboard/types';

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
    { symbol: 'AAPL', rank: 1, score: 98, details: { sector: 'Tech', rating: 'A+' } },
    { symbol: 'MSFT', rank: 2, score: 92, details: { sector: 'Tech', rating: 'A' } }
  ],
  schedule_interval: '15m',
  schedule_timezone: 'America/New_York'
};

 (async () => {
  const runCalls: number[] = [];
  const toggleCalls: boolean[] = [];

  const { container } = render(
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
    assert(view.getByText('DAILY'), 'should render schedule frequency');
    assert(view.getByText('09:30'), 'should render schedule time of day');
    assert(view.getByText('America/New_York'), 'should render schedule timezone');
    assert(view.getByText('周二、周四、周六'), 'should render weekdays');
    assert(view.getByText('每月 15 日'), 'should render day-of-month copy');

    assert(view.getByText('IB 订阅参数'), 'should render profile card header');
    assert(view.getByText('STK'), 'should render instrument value');
    assert(view.getByText('NASDAQ'), 'should render location value');

    assert(view.getByText('子策略模板'), 'should render child template header');
    assert(view.getByText('swing-child'), 'should render child strategy type');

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
  let resolveSchedule: ((payload: ScannerScheduleUpdatePayload) => void) | null = null;
  const scheduleSaved = new Promise<ScannerScheduleUpdatePayload>((resolve) => {
    resolveSchedule = resolve;
  });

  const minimalSummary: StrategyDetailSummary = {
    id: 'sched-1',
    name: 'Scheduler'
  };

  const { container } = render(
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
      within(scheduleCard!).getByPlaceholderText('例如：daily');
    });

    fireEvent.change(within(scheduleCard!).getByPlaceholderText('例如：daily'), { target: { value: 'weekly' } });
    fireEvent.change(within(scheduleCard!).getByLabelText('触发时间'), { target: { value: '08:45' } });
    fireEvent.change(within(scheduleCard!).getByPlaceholderText('例如：America/New_York'), {
      target: { value: 'America/Chicago' }
    });
    fireEvent.change(within(scheduleCard!).getByLabelText('偏移（秒）'), { target: { value: '30' } });
    fireEvent.change(within(scheduleCard!).getByLabelText('月度日'), { target: { value: '12' } });

    await user.click(within(scheduleCard!).getByLabelText('周一'));
    await user.click(within(scheduleCard!).getByLabelText('周五'));

    await user.click(within(scheduleCard!).getByRole('button', { name: '保存' }));

    const savedSchedule = await scheduleSaved;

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
  let resolveProfile: ((payload: ScannerProfileUpdatePayload) => void) | null = null;
  const profileSaved = new Promise<ScannerProfileUpdatePayload>((resolve) => {
    resolveProfile = resolve;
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

    fireEvent.click(within(profileCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => {
      within(profileCard!).getByRole('button', { name: '保存' });
    });
    const editingProfileCard = profileCard as HTMLElement;

    fireEvent.change(within(editingProfileCard!).getByRole('textbox', { name: 'Instrument' }), {
      target: { value: 'FUT' }
    });
    fireEvent.change(within(editingProfileCard!).getByRole('textbox', { name: 'Location' }), {
      target: { value: 'GLOBEX' }
    });
    fireEvent.change(within(editingProfileCard!).getByRole('textbox', { name: 'Scan Code' }), {
      target: { value: 'HOT_BY_VOLUME' }
    });
    fireEvent.change(within(editingProfileCard!).getByRole('spinbutton', { name: 'Number of Rows' }), {
      target: { value: '25' }
    });

    const filterKeyInputs = within(editingProfileCard!).getAllByPlaceholderText('键');
    const filterValueInputs = within(editingProfileCard!).getAllByPlaceholderText('值');
    fireEvent.change(filterKeyInputs[0]!, { target: { value: 'market-cap' } });
    fireEvent.change(filterValueInputs[0]!, { target: { value: 'over-1B' } });

    const removeButtons = within(editingProfileCard!).getAllByRole('button', { name: '删除' });
    if (removeButtons.length > 1) {
      fireEvent.click(removeButtons[1]!);
    }

    fireEvent.click(within(editingProfileCard!).getByRole('button', { name: '添加过滤条件' }));
    const newFilterKeys = within(editingProfileCard!).getAllByPlaceholderText('键');
    const newFilterValues = within(editingProfileCard!).getAllByPlaceholderText('值');
    fireEvent.change(newFilterKeys[newFilterKeys.length - 1]!, { target: { value: 'sector' } });
    fireEvent.change(newFilterValues[newFilterValues.length - 1]!, { target: { value: 'technology' } });

    fireEvent.click(within(editingProfileCard!).getByRole('button', { name: '保存' }));

    const savedProfile = await profileSaved;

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
    const childCard = view.getByText('子策略模板').closest('section');
    assert(childCard, 'child card should exist');

    fireEvent.click(within(childCard!).getByRole('button', { name: '编辑' }));
    await waitFor(() => {
      within(childCard!).getByRole('button', { name: '保存' });
    });

    fireEvent.change(within(childCard!).getByRole('textbox', { name: '模板标识' }), {
      target: { value: 'momentum-child' }
    });

    const numberInputs = within(childCard!).getAllByRole('spinbutton');
    fireEvent.change(numberInputs[0]!, { target: { value: '5' } });
    fireEvent.change(numberInputs[1]!, { target: { value: '10' } });

    const parameterValueInputs = within(childCard!).getAllByPlaceholderText('参数值');
    fireEvent.change(parameterValueInputs[0]!, { target: { value: '0.75' } });
    const deleteButtons = within(childCard!).getAllByRole('button', { name: '删除' });
    if (deleteButtons.length > 1) {
      fireEvent.click(deleteButtons[1]!);
    }

    fireEvent.click(within(childCard!).getByRole('button', { name: '添加参数' }));
    const newParamKeys = within(childCard!).getAllByPlaceholderText('参数名');
    const newParamValues = within(childCard!).getAllByPlaceholderText('参数值');
    fireEvent.change(newParamKeys[newParamKeys.length - 1]!, { target: { value: 'timeframe' } });
    fireEvent.change(newParamValues[newParamValues.length - 1]!, { target: { value: '1d' } });

    fireEvent.click(within(childCard!).getByRole('button', { name: '保存' }));

    const savedChild = await childSaved;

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
    const view = within(container);
    assert(view.getByText('保存成功'), 'schedule success badge should render');
    assert(view.getAllByRole('alert').length >= 2, 'error banners should be visible');
  } finally {
    cleanup();
    container.remove();
  }
})();
