import React from 'react';
import { JSDOM } from 'jsdom';
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import ScannerChildrenTab from './ScannerChildrenTab';
import type {
  ScannerChildViewModel,
  ScannerRuntimeViewModel,
  ScannerSelectionViewModel
} from '../../../../types/strategies';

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

const baseRuntime: ScannerRuntimeViewModel = {
  strategyId: 'scanner-1',
  strategyName: 'Mean Reversion Scanner',
  status: 'running',
  triggerReason: '手动触发',
  lastRun: '2024-06-14T10:00:00.000Z',
  lastError: null,
  lastUpdated: '2024-06-14T10:05:00.000Z',
  lastStopped: null,
  maxChildren: 12,
  selectionLimit: 15,
  childStrategyType: 'swing-child',
  totalCandidates: 42,
  scheduleInterval: '15m',
  scheduleTimezone: 'America/New_York',
  refreshedAt: '2024-06-14T10:06:30.000Z',
  metadata: { note: '手动执行后记录', streaming: true },
  overrides: ['TSLA', 'NVDA']
};

const baseChild: ScannerChildViewModel = {
  id: 'child-1',
  name: 'Breakout Alpha',
  symbol: 'TSLA',
  status: 'running',
  pnl: 1234.56,
  realizedPnl: 900.12,
  unrealizedPnl: 334.44,
  trades: 18,
  runtimeSeconds: 3600,
  originFile: 'strategies/breakout_alpha.py',
  originModule: 'strategies.breakout_alpha',
  originPath: '/app/strategies/breakout_alpha.py',
  parentStrategyId: 'parent-1',
  metrics: { sharpe: 1.2, is_receiving_data: false },
  startedAt: '2024-06-14T09:00:00.000Z',
  updatedAt: '2024-06-14T10:05:00.000Z'
};

const baseSelection: ScannerSelectionViewModel = {
  symbol: 'AAPL',
  rank: 1,
  score: 1.235,
  price: 190.12,
  change: 2.45,
  changePercent: 1.23,
  volume: 1200,
  contractId: 1001,
  details: { sector: 'Technology', beta: 1.1 }
};

const createProps = (
  overrides: Partial<React.ComponentProps<typeof ScannerChildrenTab>> = {}
): React.ComponentProps<typeof ScannerChildrenTab> => ({
  strategyId: 'parent-1',
  strategyName: 'Mean Reversion Scanner',
  runtime: baseRuntime,
  childItems: [baseChild],
  selections: [baseSelection],
  overrides: baseRuntime.overrides,
  loading: false,
  refreshing: false,
  submitting: false,
  error: null,
  onRefresh: async () => undefined,
  onSubmitOverrides: async () => undefined,
  streaming: true,
  onRetrySubscription: async () => undefined,
  ...overrides
});

(async () => {
  const user = userEvent.setup({ document: window.document });
  const refreshCalls: number[] = [];
  const toggleSubmissions: string[][] = [];
  const retryCalls: Array<string | null> = [];

  const { container } = render(
    <ScannerChildrenTab
      {...createProps({
        onRefresh: async () => {
          refreshCalls.push(Date.now());
        },
        onSubmitOverrides: async (symbols) => {
          toggleSubmissions.push(symbols);
        },
        onRetrySubscription: async (symbol) => {
          retryCalls.push(symbol ?? null);
        }
      })}
    />
  );

  try {
    assert(screen.getByText('运行概览'), 'should render overview section header');
    assert(screen.getByText('Mean Reversion Scanner'), 'should render strategy name in overview');
    assert(screen.getByText('ID：parent-1'), 'should render strategy identifier');
    assert(screen.getByText('Streaming 已开启'), 'should render streaming badge');
    assert(screen.getByText('运行中'), 'should render formatted runtime status');
    assert(screen.getByText('原因：手动触发'), 'should render trigger reason when present');
    assert(screen.getByText('候选数量'), 'should render candidate label');
    assert(screen.getByText('42'), 'should render total candidates');
    assert(screen.getByText('筛选上限：15'), 'should render selection limit hint');
    assert(screen.getByText('America/New_York'), 'should render schedule timezone');
    assert(screen.getByText('筛选结果（Top 10）'), 'should render selection table header');

    const selectionRow = screen.getByText('AAPL').closest('tr');
    assert(selectionRow, 'should render selection entry row');
    const selectionScope = within(selectionRow!);
    assert(selectionScope.getByText('1'), 'should render selection rank');
    assert(selectionScope.getByText('AAPL'), 'should render selection symbol');
    assert(selectionScope.getByText('1.235'), 'should render formatted selection score');
    assert(selectionScope.getByText('+1.23%'), 'should render formatted change percent');
    assert(
      selectionScope.getByText((content) => content === '1,200' || content === '1200'),
      'should render formatted volume'
    );

    const childRow = screen.getByText('Breakout Alpha').closest('tr');
    assert(childRow, 'should render child runtime row');
    const childScope = within(childRow!);
    assert(childScope.getByText('strategies/breakout_alpha.py'), 'should render child origin path');
    assert(childScope.getByText('TSLA'), 'should render child symbol');
    assert(childScope.getByText('运行中'), 'should render child status translation');
    assert(childScope.getByText('数据中断'), 'should render data feed status');
    assert(
      childScope.getByText((text) => /1,234\.56/.test(text) || /1234\.56/.test(text)),
      'should render formatted child pnl'
    );
    assert(
      childScope.getByText((text) => /18/.test(text)),
      'should render child trade count'
    );
    assert(childScope.getByText('1h 0m'), 'should render runtime duration');

    const retryButton = childScope.getByRole('button', { name: '重试订阅' });
    await user.click(retryButton);
    await waitFor(() => {
      assert(retryCalls.length === 1, 'retry handler should be invoked after clicking retry');
    });
    assert(retryCalls[0] === 'TSLA', 'retry handler should receive the child symbol');

    baseRuntime.overrides.forEach((symbol) => {
      assert(screen.getByText(symbol), 'should render override chip');
    });

    const refreshButton = screen.getByRole('button', { name: '刷新' });
    await user.click(refreshButton);
    assert(refreshCalls.length === 1, 'refresh handler should be invoked when clicking refresh');

    const textarea = screen.getByLabelText('输入 Symbol 列表（逗号或空格分隔）') as HTMLTextAreaElement;
    await user.clear(textarea);
    await user.type(textarea, 'msft nvda');
    const submitButton = screen.getByRole('button', { name: '提交覆盖列表' });
    await user.click(submitButton);
    const lastSubmission = toggleSubmissions[toggleSubmissions.length - 1];
    assert(lastSubmission, 'submissions should be recorded');
    assert(
      lastSubmission.length === 2 && lastSubmission[0] === 'MSFT' && lastSubmission[1] === 'NVDA',
      'submit handler should receive parsed symbols in uppercase'
    );
  } finally {
    cleanup();
    container.remove();
  }
})();

(async () => {
  const user = userEvent.setup({ document: window.document });
  const refreshLog: number[] = [];
  const submissionLog: string[][] = [];

  const { rerender, container } = render(
    <ScannerChildrenTab
      {...createProps({
        loading: true,
        refreshing: false,
        error: '服务异常',
        onRefresh: async () => {
          refreshLog.push(Date.now());
          await new Promise<void>((resolve) => {
            setTimeout(() => resolve(), 0);
          });
        },
        onSubmitOverrides: async (symbols) => {
          submissionLog.push(symbols);
          throw new Error('提交失败');
        }
      })}
    />
  );

  try {
    assert(screen.getByText('加载中...'), 'should render loading banner when loading');
    assert(screen.getByText('服务异常'), 'should render remote error message');

    rerender(
      <ScannerChildrenTab
        {...createProps({
          refreshing: true,
          loading: false,
          error: null,
          onRefresh: async () => {
            refreshLog.push(Date.now());
            await new Promise<void>((resolve) => {
              setTimeout(() => resolve(), 0);
            });
          },
          onSubmitOverrides: async (symbols) => {
            submissionLog.push(symbols);
          }
        })}
      />
    );

    assert(screen.getByText('正在刷新...'), 'should render refreshing hint when refreshing');

    rerender(
      <ScannerChildrenTab
        {...createProps({
          onRefresh: async () => {
            refreshLog.push(Date.now());
            await new Promise<void>((resolve) => {
              setTimeout(() => resolve(), 0);
            });
          },
          onSubmitOverrides: async (symbols) => {
            submissionLog.push(symbols);
          }
        })}
      />
    );

    const refreshButton = screen.getByRole('button', { name: '刷新' });
    await user.click(refreshButton);
    const pendingRefresh = await screen.findByRole('button', { name: '刷新中…' });
    assert(pendingRefresh.hasAttribute('disabled'), 'refresh button should be disabled while pending');
    await screen.findByRole('button', { name: '刷新' });
    assert(refreshLog.length === 1, 'refresh handler should be called once');

    const textarea = screen.getByLabelText('输入 Symbol 列表（逗号或空格分隔）') as HTMLTextAreaElement;
    await user.clear(textarea);
    await user.type(textarea, 'spy, qqq');
    const submitButton = screen.getByRole('button', { name: '提交覆盖列表' });
    await user.click(submitButton);
    const pendingSubmit = await screen.findByRole('button', { name: '提交中…' });
    assert(pendingSubmit.hasAttribute('disabled'), 'submit button should be disabled while submitting');
    assert(
      submissionLog.some((entry) => entry.join(',') === 'SPY,QQQ'),
      'submit handler should be invoked with parsed symbols'
    );
    await screen.findByRole('button', { name: '提交覆盖列表' });
    assert(screen.getByText('提交失败'), 'local submission error should be rendered');
  } finally {
    cleanup();
    container.remove();
  }
})();

