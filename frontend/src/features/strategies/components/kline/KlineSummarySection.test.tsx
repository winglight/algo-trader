import React, { createRef } from 'react';
import { JSDOM } from 'jsdom';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import KlineSummarySection from './KlineSummarySection';
import type { StrategyScheduleWindow } from '@features/dashboard/types';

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

const scheduleWindows: StrategyScheduleWindow[] = [
  { start: '09:30', end: '16:00' },
  { start: '19:00', end: '20:00' }
];

(async () => {
  const user = userEvent.setup({ document: window.document });
  const startEditCalls: number[] = [];

  const { container } = render(
    <KlineSummarySection
      summarySymbol="ESM4"
      resolvedSymbol="ESM4"
      isEditing={false}
      summarySaving={false}
      summaryMessage="保存成功"
      summaryTone="success"
      onStartEdit={() => {
        startEditCalls.push(Date.now());
      }}
      onSymbolChange={() => undefined}
      onSymbolBlur={() => undefined}
      onSymbolKeyDown={() => undefined}
      symbolEditorRef={createRef<HTMLInputElement>()}
      canEditSymbol={true}
      scheduleWindows={scheduleWindows}
      timezone="America/New_York"
      description="测试策略描述"
      dataSourceLabel="Historical Feed"
      intervalLabel="1 Minute"
      lookbackLabel="30 Days"
      aggregationLabel="VWAP"
      optimizerAssessment={{ issues: [], filePath: '/tmp/optimizer.json' }}
    />
  );

  try {
    assert(screen.getByText('K 线策略概览'), 'should render card header');
    assert(screen.getByText('Primary Symbol'), 'should render symbol label');
    assert(screen.getByText('ESM4'), 'should render resolved symbol');
    assert(screen.getByRole('button', { name: '编辑' }), 'should render edit button');
    assert(screen.getByText('Historical Feed'), 'should render data source');
    assert(screen.getByText('1 Minute'), 'should render interval');
    assert(screen.getByText('30 Days'), 'should render lookback label');
    assert(screen.getByText('VWAP'), 'should render aggregation label');
    assert(screen.getByText('09:30 → 16:00'), 'should render primary schedule window');
    assert(screen.getByText('America/New_York'), 'should render timezone');
    assert(screen.getByText('测试策略描述'), 'should render description');
    assert(screen.getByText('19:00 → 20:00'), 'should render secondary schedule badge');
    assert(screen.getByText('保存成功'), 'should render summary status message');
    assert(screen.getByText('优化器输出已保存：/tmp/optimizer.json'), 'should render optimizer success message');

    const editButton = screen.getByRole('button', { name: '编辑' });
    await user.click(editButton);
    assert(startEditCalls.length === 1, 'clicking edit should invoke handler');
  } finally {
    cleanup();
    container.remove();
  }
})();

(async () => {
  const user = userEvent.setup({ document: window.document });
  const changeValues: string[] = [];
  let blurCount = 0;
  let keyDownCount = 0;

  const ref = createRef<HTMLInputElement>();

  const { container } = render(
    <KlineSummarySection
      summarySymbol=""
      resolvedSymbol="MNQH4"
      isEditing={true}
      summarySaving={false}
      summaryMessage="保存失败"
      summaryTone="error"
      onStartEdit={() => undefined}
      onSymbolChange={(event) => {
        changeValues.push(event.target.value);
      }}
      onSymbolBlur={() => {
        blurCount += 1;
      }}
      onSymbolKeyDown={() => {
        keyDownCount += 1;
      }}
      symbolEditorRef={ref}
      canEditSymbol={true}
      scheduleWindows={[]}
      timezone="UTC"
      description=""
      dataSourceLabel=""
      intervalLabel={null}
      lookbackLabel={null}
      aggregationLabel={null}
      optimizerAssessment={{ issues: ['参数缺失', '数据不足'], filePath: null }}
      placeholder="例如：MNQ"
    />
  );

  try {
    const input = screen.getByPlaceholderText('例如：MNQ') as HTMLInputElement;
    await user.click(input);
    await user.type(input, 'mnq');
    await user.keyboard('{Enter}');
    await user.tab();

    assert(changeValues.some((value) => value.includes('mnq')), 'should capture symbol change values');
    assert(keyDownCount >= 1, 'should track keydown events when typing');
    assert(blurCount >= 1, 'should call blur handler when focus leaves input');

    assert(screen.getByText('Data Feed'), 'should render data feed label');
    assert(screen.getByText('Market Data Feed'), 'should use fallback data source label');
    assert(screen.getByText('未配置'), 'should render fallback interval label');
    assert(screen.getByText('默认全天'), 'should render default schedule hint');
    assert(screen.getByText('暂无描述'), 'should render description fallback');
    assert(screen.getByText('参数缺失；数据不足'), 'should render optimizer issues message');

    const editButton = screen.getByRole('button', { name: '编辑' });
    assert(editButton.hasAttribute('disabled'), 'edit button should be disabled while editing');
  } finally {
    cleanup();
    container.remove();
  }
})();

