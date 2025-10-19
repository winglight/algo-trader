import React from 'react';
import { JSDOM } from 'jsdom';
import { cleanup, render, fireEvent, within, waitFor } from '@testing-library/react';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { MemoryRouter } from 'react-router-dom';
import OptimizerPlanComparePage from '../OptimizerPlanComparePage';
import authReducer from '@store/slices/authSlice';
import * as optimizerService from '@services/optimizerApi';

type Assertion = (condition: unknown, message: string) => asserts condition;

const assert: Assertion = (condition, message) => {
  if (!condition) {
    throw new Error(message);
  }
};

const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });

(globalThis as unknown as Record<string, unknown>).window = dom.window;
(globalThis as unknown as Record<string, unknown>).document = dom.window.document;
(globalThis as unknown as Record<string, unknown>).HTMLElement = dom.window.HTMLElement;
(globalThis as unknown as Record<string, unknown>).Node = dom.window.Node;
(globalThis as unknown as Record<string, unknown>).navigator = dom.window.navigator;
(globalThis as unknown as Record<string, unknown>).MutationObserver = dom.window.MutationObserver;

const baseAuthState = authReducer(undefined, { type: '@@INIT' });

const store = configureStore({
  reducer: { auth: authReducer },
  preloadedState: {
    auth: {
      ...baseAuthState,
      status: 'authenticated',
      token: 'token',
      showLoginDialog: false
    }
  }
});

const waitForUpdate = () => new Promise((resolve) => setTimeout(resolve, 0));

// Mock data for testing
const mockParameterGroups = [
  {
    planId: 'plan-1',
    planName: '计划一号',
    symbol: 'ESM4',
    horizon: '1D',
    metrics: {
      sharpeRatio: 1.5,
      totalReturn: 0.24,
      maxDrawdown: 0.15,
      score: 92
    },
    rankings: {
      sharpeRatio: 1,
      totalReturn: 2,
      maxDrawdown: 3
    }
  },
  {
    planId: 'plan-2',
    planName: '计划二号',
    symbol: 'NQM4',
    horizon: '1D',
    metrics: {
      sharpeRatio: 1.2,
      totalReturn: 0.3,
      maxDrawdown: 0.05,
      score: 95
    },
    rankings: {
      sharpeRatio: 3,
      totalReturn: 1,
      maxDrawdown: 2
    }
  },
  {
    planId: 'plan-3',
    planName: '计划三号',
    symbol: 'CLM4',
    horizon: '1W',
    metrics: {
      sharpeRatio: 0.9,
      totalReturn: 0.12,
      maxDrawdown: 0.08,
      score: 80
    },
    rankings: {
      sharpeRatio: 2,
      totalReturn: 3,
      maxDrawdown: 1
    }
  }
];

const mockParameterGroupPayloads = mockParameterGroups.map((group) => ({
  plan_id: group.planId,
  plan_name: group.planName,
  symbol: group.symbol,
  horizon: group.horizon,
  metrics: {
    sharpe_ratio: group.metrics.sharpeRatio,
    total_return: group.metrics.totalReturn,
    max_drawdown: group.metrics.maxDrawdown,
    score: group.metrics.score
  },
  rankings: {
    sharpe_ratio: group.rankings.sharpeRatio,
    total_return: group.rankings.totalReturn,
    max_drawdown: group.rankings.maxDrawdown
  }
}));

void (async () => {
  const originalFetch = globalThis.fetch;
  const typedGlobal = globalThis as typeof globalThis & { fetch: typeof fetch };
  typedGlobal.fetch = (async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : '';
    if (url.includes('/optimize/parameter-groups')) {
      return new Response(JSON.stringify({ groups: mockParameterGroupPayloads }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' }
      });
    }
    throw new Error(`未处理的请求: ${url}`);
  }) as typeof fetch;

  try {
    const view = render(
      <Provider store={store}>
        <MemoryRouter>
          <OptimizerPlanComparePage />
        </MemoryRouter>
      </Provider>
    );

    await waitForUpdate();

    assert(view.getByText('参数组横评') !== undefined, '页面应渲染标题');
    await waitFor(() => {
      assert(view.getByText('计划一号') !== undefined, '页面应展示返回的数据中的计划名称');
    });
    await waitFor(() => {
      assert(view.getByText('ESM4') !== undefined, '页面应展示标的符号');
    });

    const horizonHeading = view.getByRole('heading', { level: 2, name: '1D' });
    const horizonSection = horizonHeading.closest('section');
    assert(horizonSection !== null, '应当找到对应周期的表格区块');

    const resolveFirstCardText = () => {
      const cards = within(horizonSection as HTMLElement).getAllByTestId('plan-aggregate-card');
      const firstCard = cards[0] ?? null;
      return firstCard?.textContent ?? '';
    };

    assert(resolveFirstCardText().includes('均值 24.00%'), '应当展示收益率均值指标');

    assert(resolveFirstCardText().includes('计划一号'), '默认应按照夏普比率均值排序，将计划一号置于首卡');

    const drawdownButton = within(horizonSection as HTMLElement).getByRole('button', { name: '最大回撤' });
    fireEvent.click(drawdownButton);
    await waitForUpdate();

    assert(
      resolveFirstCardText().includes('计划二号'),
      '切换最大回撤排序后应将回撤更小的计划置于首位'
    );
  } finally {
    typedGlobal.fetch = originalFetch;
    await cleanup();
  }
})();
