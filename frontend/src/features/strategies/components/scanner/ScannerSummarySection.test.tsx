import React from 'react';
import { JSDOM } from 'jsdom';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import ScannerSummarySection from './ScannerSummarySection';
import type { StrategyDetailSummary, StrategyItem } from '@features/dashboard/types';
import type { ScannerRuntimeState } from '@features/dashboard/types';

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

const strategy: StrategyItem = {
  id: 'parent-1',
  name: 'Mean Reversion',
  symbol: 'MRV',
  status: 'running',
  mode: 'live',
  returnRate: 0.12
};

const summary: StrategyDetailSummary = {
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

const runtime: ScannerRuntimeState = {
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
      strategy={strategy}
      summary={summary}
      runtime={runtime}
      refreshedAt="2024-06-14T10:05:00.000Z"
      streamingEnabled={true}
      controlsDisabled={false}
      controlsDisabledReason={null}
      onRunScan={() => {
        runCalls.push(Date.now());
      }}
      onToggleStreaming={(next) => {
        toggleCalls.push(next);
      }}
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
    assert(screen.getByText('父策略：active'), 'should render parent strategy status');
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
  let runCount = 0;
  const toggleValues: boolean[] = [];

  const minimalSummary: StrategyDetailSummary = {
    id: 'parent-1',
    name: 'Mean Reversion'
  };

  const minimalRuntime: ScannerRuntimeState = {
    status: null,
    trigger_reason: null,
    total_candidates: null,
    last_run: null,
    selections: [],
    metadata: null
  };

  const { container } = render(
    <ScannerSummarySection
      strategy={{ ...strategy, status: 'stopped' }}
      summary={minimalSummary}
      runtime={minimalRuntime}
      refreshedAt="invalid-timestamp"
      streamingEnabled={false}
      controlsDisabled={true}
      controlsDisabledReason="权限不足"
      onRunScan={() => {
        runCount += 1;
      }}
      onToggleStreaming={(next) => {
        toggleValues.push(next);
      }}
    />
  );

  try {
    assert(screen.getByText('未配置'), 'should render fallback text for missing schedule');
    assert(screen.getByText('UTC'), 'should default timezone to UTC');
    assert(screen.getByText('默认工作日'), 'should render default weekdays');
    assert(screen.getByText('—'), 'should render placeholder for missing day of month');
    assert(screen.getByText('未配置额外过滤条件。'), 'should render empty filter hint');
    assert(screen.getByText('子策略参数未配置。'), 'should render empty child parameter hint');
    assert(screen.getByText('最新扫描'), 'should render results card header');
    assert(screen.getByText('父策略：stopped'), 'should render provided strategy status');
    assert(screen.getByText('状态：未知'), 'should render fallback runtime status');
    assert(screen.getByText('触发原因：—'), 'should render fallback trigger reason');
    assert(screen.getByText('刷新：invalid-timestamp'), 'should use original string when timestamp invalid');
    assert(screen.getByText('最近错误'), 'should render last error label');
    assert(screen.getByText('暂无扫描结果，请稍后刷新。'), 'should render empty selections hint');
    assert(screen.getByText('开启 Streaming 后将自动在 60 秒后停止。'), 'should render streaming hint');
    assert(screen.getByText('权限不足'), 'should render disabled reason');

    const runButton = screen.getByRole('button', { name: 'Run Scan' });
    assert(runButton.hasAttribute('disabled'), 'run button should be disabled when controls disabled');
    await user.click(runButton);
    assert(runCount === 0, 'run handler should not be invoked when disabled');

    const toggleButton = screen.getByRole('button', { name: 'Start Streaming' });
    assert(toggleButton.hasAttribute('disabled'), 'toggle button should be disabled when controls disabled');
    await user.click(toggleButton);
    assert(toggleValues.length === 0, 'toggle handler should not be invoked when disabled');
  } finally {
    cleanup();
    container.remove();
  }
})();

