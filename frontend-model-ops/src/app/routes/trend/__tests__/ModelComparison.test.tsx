import { render, screen, waitFor, act } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { configureStore } from '@reduxjs/toolkit';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, afterAll, describe, expect, test, vi } from 'vitest';

import ModelComparison from '../ModelComparison';
import authReducer from '../../../../store/slices/authSlice';
import jobsReducer from '../../../../store/slices/jobsSlice';
import registryReducer from '../../../../store/slices/registrySlice';
import eventsReducer from '../../../../store/slices/eventsSlice';
import type { TrainingMonitorSnapshot, TrainingTelemetryEvent } from '../TrainingMonitorDrawer';

const mockGet = vi.fn();
const mockPost = vi.fn();
const mockResolve = vi.fn();

vi.mock('@services/api/client', () => ({
  modelOpsClient: {
    get: (...args: unknown[]) => mockGet(...args),
    post: (...args: unknown[]) => mockPost(...args),
    resolve: (...args: unknown[]) => mockResolve(...args)
  }
}));

class MockEventSource {
  static instances: MockEventSource[] = [];
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  readyState = 1;
  constructor(public url: string) {
    MockEventSource.instances.push(this);
  }
  emit(data: TrainingTelemetryEvent) {
    this.onmessage?.({ data: JSON.stringify(data) } as MessageEvent);
  }
  fail() {
    this.onerror?.();
  }
  close() {
    this.readyState = 2;
  }
}

vi.stubGlobal('EventSource', MockEventSource as unknown as typeof EventSource);

function createTestStore() {
  return configureStore({
    reducer: {
      auth: authReducer,
      jobs: jobsReducer,
      registry: registryReducer,
      events: eventsReducer
    }
  });
}

const catalogResponse = {
  supportedModels: [
    {
      modelKey: 'patch-minute-alpha',
      displayName: 'PatchTST 分钟级 Alpha',
      version: 'v2.1.0',
      family: '补丁 Transformer',
      status: 'available',
      capabilities: [
        { id: 'long-horizon', label: '长序列预测' },
        { id: 'uncertainty', label: '不确定度估计' }
      ],
      requiredGranularity: '1m',
      defaultConverter: 'PatchTensorBuilder',
      latestTraining: {
        jobId: 'job-101',
        status: 'succeeded',
        finishedAt: '2024-05-01T08:00:00Z',
        metrics: { MAE: 0.12, Sharpe: 1.8 },
        summary: 'MAE 0.12 · Sharpe 1.8'
      },
      compatibility: {
        status: 'compatible'
      }
    },
    {
      modelKey: 'deeplob-minute',
      displayName: 'DeepLOB 高频模型',
      version: 'v1.6.3',
      family: 'LOB/高频',
      status: 'maintenance',
      capabilities: [
        { id: 'hf-trade', label: '高频交易信号' }
      ],
      requiredGranularity: 'tick/1m',
      defaultConverter: 'LOBAssembler',
      compatibility: {
        status: 'warning',
        message: '当前工作区缺少 L2 盘口数据，需补齐后再训练。'
      }
    }
  ]
};

const contextualCopyByModel: Record<string, unknown> = {
  'patch-minute-alpha': {
    modelKey: 'patch-minute-alpha',
    headline: 'PatchTST 分钟级 Alpha',
    summary: '补丁 Transformer，适用于分钟级行情并可叠加日历特征。',
    sections: [
      {
        title: '适用场景',
        items: ['分钟级多资产预测', '需要不确定度评估的风险策略']
      }
    ],
    compatibilityNotice: null
  },
  'deeplob-minute': {
    modelKey: 'deeplob-minute',
    headline: 'DeepLOB 高频模型',
    summary: '基于盘口张量的 CNN 模型，需要 LOBAssembler 转换器支持。',
    sections: [
      {
        title: '上线提示',
        items: ['确保撮合引擎启用 LOB streaming', '准备 GPU 资源以支持推理']
      }
    ],
    compatibilityNotice: {
      level: 'warning',
      message: '未检测到订单簿张量，将回退至分钟 K 线构造，性能可能下降。'
    }
  }
};

const monitorSnapshot: TrainingMonitorSnapshot = {
  modelKey: 'deeplob-minute',
  activeJob: {
    jobId: 'job-777',
    modelKey: 'deeplob-minute',
    datasetId: 'dataset-lob',
    currentStage: '数据校验',
    status: 'failed',
    progress: 25,
    elapsedSeconds: 180,
    gpuUtilisation: 72,
    memoryUtilisation: 48,
    stages: [
      { name: '数据校验', status: 'running', progress: 25 },
      { name: '特征生成', status: 'pending', progress: 0 }
    ],
    logs: [
      { timestamp: '2024-05-04T02:00:00Z', message: '开始执行数据校验' }
    ]
  },
  history: [
    {
      jobId: 'job-700',
      modelKey: 'deeplob-minute',
      datasetId: 'dataset-lob',
      status: 'succeeded',
      finishedAt: '2024-04-30T10:00:00Z',
      metrics: { Precision: 0.71 },
      summary: 'Precision 0.71 · Recall 0.64'
    }
  ]
};

function prepareSuccessfulMocks() {
  mockGet.mockImplementation((path: string, options?: { query?: Record<string, string> }) => {
    if (path === 'model_catalog') {
      return Promise.resolve(catalogResponse);
    }
    if (path.startsWith('models/') && path.endsWith('/contextual-copy')) {
      const key = path.split('/')[1];
      return Promise.resolve(contextualCopyByModel[key]);
    }
    if (path === 'training/monitor') {
      const modelKey = options?.query?.model_key ?? 'deeplob-minute';
      const snapshot = modelKey === 'deeplob-minute' ? monitorSnapshot : { ...monitorSnapshot, modelKey };
      return Promise.resolve(snapshot);
    }
    throw new Error(`Unhandled GET ${path}`);
  });
  mockPost.mockResolvedValue(undefined);
  mockResolve.mockImplementation((path: string, query?: Record<string, string>) => {
    const params = new URLSearchParams(query ?? {}).toString();
    return params ? `${path}?${params}` : path;
  });
}

describe('ModelComparison', () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockPost.mockReset();
    mockResolve.mockReset();
    MockEventSource.instances = [];
    prepareSuccessfulMocks();
  });

  afterAll(() => {
    vi.unstubAllGlobals();
  });

  test('renders catalog, contextual copy and reacts to training events', async () => {
    const store = createTestStore();
    const user = userEvent.setup();

    render(
      <Provider store={store}>
        <MemoryRouter initialEntries={["/trend/models"]}>
          <ModelComparison />
        </MemoryRouter>
      </Provider>
    );

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('model_catalog', { query: { supported: 'true' } }));

    expect(await screen.findByRole('heading', { name: 'PatchTST 分钟级 Alpha' })).toBeInTheDocument();
    const converterLabel = screen.getByText('默认转换器');
    expect(converterLabel.nextElementSibling).toHaveTextContent('PatchTensorBuilder');
    expect(screen.getByText(/最近训练：成功/)).toBeInTheDocument();

    const select = screen.getByLabelText('Choose model') as HTMLSelectElement;
    await act(async () => {
      await user.selectOptions(select, 'deeplob-minute');
    });

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('models/deeplob-minute/contextual-copy'));
    expect(await screen.findByRole('alert')).toHaveTextContent('未检测到订单簿张量');

    const monitorButton = screen.getByRole('button', { name: '训练监控' });
    await act(async () => {
      await user.click(monitorButton);
    });

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('training/monitor', { query: { model_key: 'deeplob-minute' } }));

    expect(await screen.findByText('任务 ID')).toBeInTheDocument();
    expect(await screen.findByRole('heading', { name: '数据校验' })).toBeInTheDocument();

    const source = MockEventSource.instances[0];
    const progressEvent: TrainingTelemetryEvent = {
      type: 'training_progress_update',
      jobId: 'job-777',
      modelKey: 'deeplob-minute',
      datasetId: 'dataset-lob',
      stage: '特征生成',
      progress: 0.62,
      elapsedSeconds: 420,
      gpuUtilisation: 80,
      memoryUtilisation: 52,
      message: '特征生成进行中',
      timestamp: '2024-05-04T02:10:00Z'
    };
    act(() => {
      source.emit(progressEvent);
    });

    await waitFor(() => {
      expect(screen.getAllByText('特征生成').length).toBeGreaterThan(0);
      expect(store.getState().events.buffer['training.telemetry']?.length).toBeGreaterThan(0);
    });

    const failedEvent: TrainingTelemetryEvent = {
      type: 'training_job_failed',
      jobId: 'job-777',
      modelKey: 'deeplob-minute',
      datasetId: 'dataset-lob',
      status: 'failed',
      failureStage: '特征生成',
      summary: '特征生成阶段缺少盘口张量',
      metrics: { 'error-code': 'missing_lob' },
      timestamp: '2024-05-04T02:12:00Z'
    };
    act(() => {
      source.emit(failedEvent);
    });

    await waitFor(() => expect(screen.getAllByText('失败').length).toBeGreaterThan(0));
    expect(screen.getAllByText(/特征生成阶段缺少盘口张量/).length).toBeGreaterThan(0);
    expect(screen.getByText(/最近训练：失败/)).toBeInTheDocument();
    expect(mockPost).toHaveBeenCalledWith('telemetry/events', expect.objectContaining({ event: 'model_training_monitor_viewed', modelKey: 'deeplob-minute' }));
  });

  test('shows retry state when monitor snapshot fails to load', async () => {
    let firstMonitorRequest = true;
    mockGet.mockImplementation((path: string, options?: { query?: Record<string, string> }) => {
      if (path === 'model_catalog') {
        return Promise.resolve(catalogResponse);
      }
      if (path.startsWith('models/') && path.endsWith('/contextual-copy')) {
        const key = path.split('/')[1];
        return Promise.resolve(contextualCopyByModel[key]);
      }
      if (path === 'training/monitor') {
        if (firstMonitorRequest) {
          firstMonitorRequest = false;
          return Promise.reject(new Error('network')); // trigger failure
        }
        return Promise.resolve(monitorSnapshot);
      }
      throw new Error(`Unhandled GET ${path}`);
    });
    mockPost.mockResolvedValue(undefined);
    mockResolve.mockImplementation((path: string, query?: Record<string, string>) => {
      const params = new URLSearchParams(query ?? {}).toString();
      return params ? `${path}?${params}` : path;
    });

    const store = createTestStore();
    const user = userEvent.setup();

    render(
      <Provider store={store}>
        <MemoryRouter initialEntries={["/trend/models"]}>
          <ModelComparison />
        </MemoryRouter>
      </Provider>
    );

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('model_catalog', { query: { supported: 'true' } }));

    await act(async () => {
      await user.selectOptions(screen.getByLabelText('Choose model'), 'deeplob-minute');
    });
    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('models/deeplob-minute/contextual-copy'));

    await act(async () => {
      await user.click(screen.getByRole('button', { name: '训练监控' }));
    });

    await waitFor(() => expect(screen.getByText('无法加载训练监控数据。')).toBeInTheDocument());

    await act(async () => {
      await user.click(screen.getByRole('button', { name: '重试' }));
    });

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('training/monitor', { query: { model_key: 'deeplob-minute' } }));
    expect(await screen.findByText('当前任务')).toBeInTheDocument();
  });
});
