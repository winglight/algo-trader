import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, test, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import JobCreationWizard from '../JobCreationWizard';
import authReducer from '../../../../store/slices/authSlice';
import jobsReducer from '../../../../store/slices/jobsSlice';
import registryReducer, { setRegistry } from '../../../../store/slices/registrySlice';
import eventsReducer from '../../../../store/slices/eventsSlice';
import { RESOURCE_TEMPLATES_UPDATED_EVENT } from '../templateEvents';

const mockGet = vi.fn();
const mockPost = vi.fn();
const mockPut = vi.fn();
const mockDelete = vi.fn();

vi.mock('@services/api/client', () => ({
  modelOpsClient: {
    get: (...args: unknown[]) => mockGet(...args),
    post: (...args: unknown[]) => mockPost(...args),
    put: (...args: unknown[]) => mockPut(...args),
    delete: (...args: unknown[]) => mockDelete(...args)
  }
}));

function createStore() {
  return configureStore({
    reducer: {
      auth: authReducer,
      jobs: jobsReducer,
      registry: registryReducer,
      events: eventsReducer
    }
  });
}

describe('JobCreationWizard', () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockPost.mockReset();
    mockPut.mockReset();
    mockDelete.mockReset();
    localStorage.clear();
  });

  test('loads cached dataset splits and seeds the display name', async () => {
    const latestSplit = {
      id: 'btc-usdt-1h-train-256-999',
      symbol: 'BTC-USDT',
      interval: '1h',
      lookbackWindow: '256 rows',
      createdAt: new Date('2024-05-10T10:00:00Z').toISOString(),
      rows: 256,
      featureCount: 32,
      startAt: new Date('2024-05-01T10:00:00Z').toISOString(),
      endAt: new Date('2024-05-10T09:59:00Z').toISOString(),
      features: ['open', 'close']
    };
    const olderSplit = {
      id: 'eth-usd-30m-train-128-111',
      symbol: 'ETH-USD',
      interval: '30m',
      lookbackWindow: '128 rows',
      createdAt: new Date('2024-04-01T10:00:00Z').toISOString(),
      rows: 128,
      featureCount: 20,
      startAt: new Date('2024-03-20T10:00:00Z').toISOString(),
      endAt: new Date('2024-03-25T10:00:00Z').toISOString(),
      features: ['open', 'close', 'volume']
    };

    mockGet.mockImplementation((path: string, options?: Record<string, unknown>) => {
      if (path === 'fusion/defaults') {
        return Promise.resolve({
          defaults: { horizon: '24h', lookback: '256 rows', fusionStrategy: 'late', window: '1h × 4' },
          synthetic: { maxRows: 512, noiseLevel: 0.05 }
        });
      }
      if (path === 'resources/templates') {
        return Promise.resolve({
          templates: [
            {
              id: 'standard',
              name: 'Standard compute',
              description: 'Balanced CPU/memory allocation',
              resources: { cpu: 4, memoryGb: 16, gpu: 0 }
            }
          ]
        });
      }
      if (path === 'datasets/splits') {
        return Promise.resolve({ splits: [olderSplit, latestSplit] });
      }
      if (path.startsWith('datasets/splits/') && path.endsWith('/features')) {
        return Promise.resolve({
          statistics: [
            { feature: 'close', mean: 1, std: 0.1, min: 0.8, max: 1.2, missingRatio: 0.01 }
          ],
          warnings: []
        });
      }
      if (path === 'models') {
        return Promise.resolve({
          models: [
            {
              name: 'trend_probability',
              displayName: 'Trend Probability',
              latestVersion: '1.2.0',
              latestVersionMetadata: {
                version: '1.2.0',
                metrics: { accuracy: 0.7821 },
                metadata: { training_window: '30d', features: ['open', 'close'] }
              }
            }
          ]
        });
      }
      if (path === 'training/monitor') {
        expect(options?.query).toEqual({ model_key: 'trend_probability' });
        return Promise.resolve({
          modelKey: 'trend_probability',
          activeJob: null,
          history: [
            {
              jobId: 'job-1',
              modelKey: 'trend_probability',
              datasetId: latestSplit.id,
              status: 'succeeded',
              finishedAt: new Date('2024-05-09T08:00:00Z').toISOString(),
              metrics: { accuracy: 0.7821 },
              summary: 'accuracy 0.7821'
            }
          ]
        });
      }
      throw new Error(`Unexpected path: ${path}`);
    });
    mockPost.mockResolvedValue({});

    const store = createStore();
    store.dispatch(
      setRegistry([
        { id: 'trend', name: 'trend_probability', version: 'v1', owner: 'quant', status: 'active' }
      ])
    );

    render(
      <MemoryRouter>
        <Provider store={store}>
          <JobCreationWizard />
        </Provider>
      </MemoryRouter>
    );

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('datasets/splits'));
    await waitFor(() =>
      expect(mockGet).toHaveBeenCalledWith(
        `datasets/splits/${encodeURIComponent(latestSplit.id)}/features`
      )
    );

    const datasetSelect = await screen.findByLabelText(/Dataset ID/i);
    expect(datasetSelect).toHaveValue(latestSplit.id);
    expect(datasetSelect).toHaveTextContent('BTC-USDT');

    const displayNameInput = screen.getByLabelText(/Display name/i) as HTMLInputElement;
    await waitFor(() => {
      expect(displayNameInput.value).toBe('Trend Probability • BTC-USDT (1h)');
    });

    expect(screen.getByText('Model summary')).toBeInTheDocument();
    await screen.findByText(/关键指标/);
    expect(screen.getByText('0.7821')).toBeInTheDocument();
    await screen.findByText(/Registry metadata/);
    expect(screen.getByText(/training_window/)).toBeInTheDocument();
    await screen.findByText(/数据规模预览/);
    expect(screen.getByText('256')).toBeInTheDocument();
    await screen.findByText(/训练时间估算/);
    expect(screen.getByText(/预计耗时/)).toBeInTheDocument();
  });

  test('applies synthetic control bounds from defaults', async () => {
    mockGet.mockImplementation((path: string, options?: Record<string, unknown>) => {
      if (path === 'fusion/defaults') {
        return Promise.resolve({
          defaults: { horizon: '24h', lookback: '256 rows', fusionStrategy: 'late', window: '1h × 4' },
          synthetic: { maxRows: 512, noiseLevel: 0.05 }
        });
      }
      if (path === 'resources/templates') {
        return Promise.resolve({ templates: [] });
      }
      if (path === 'datasets/splits') {
        return Promise.resolve({ splits: [] });
      }
      if (path === 'models') {
        return Promise.resolve({ models: [] });
      }
      if (path === 'training/monitor') {
        expect(options?.query).toEqual({ model_key: 'trend_probability' });
        return Promise.resolve({ modelKey: 'trend_probability', activeJob: null, history: [] });
      }
      throw new Error(`Unexpected path: ${path}`);
    });

    const store = createStore();
    store.dispatch(
      setRegistry([
        { id: 'trend', name: 'trend_probability', version: 'v1', owner: 'quant', status: 'active' }
      ])
    );

    render(
      <MemoryRouter>
        <Provider store={store}>
          <JobCreationWizard />
        </Provider>
      </MemoryRouter>
    );

    const rowsInput = await screen.findByLabelText(/Maximum synthetic rows/i, {
      selector: 'input'
    });
    expect(rowsInput).toHaveAttribute('max', '512');
    expect(rowsInput).toHaveAttribute('step', '1');
    expect(rowsInput).toHaveValue(512);

    const noiseInput = screen.getByLabelText(/Noise level/i, { selector: 'input' });
    expect(noiseInput).toHaveAttribute('max', '1');
    expect(noiseInput).toHaveAttribute('step', '0.01');
    expect(noiseInput).toHaveValue(0.05);
  });

  test('preserves custom display name when dataset selection changes', async () => {
    const latestSplit = {
      id: 'btc-usdt-1h-train-256-999',
      symbol: 'BTC-USDT',
      interval: '1h',
      lookbackWindow: '256 rows',
      createdAt: new Date('2024-05-10T10:00:00Z').toISOString(),
      rows: 256,
      featureCount: 32,
      startAt: new Date('2024-05-01T10:00:00Z').toISOString(),
      endAt: new Date('2024-05-10T09:59:00Z').toISOString(),
      features: ['open', 'close']
    };
    const olderSplit = {
      id: 'eth-usd-30m-train-128-111',
      symbol: 'ETH-USD',
      interval: '30m',
      lookbackWindow: '128 rows',
      createdAt: new Date('2024-04-01T10:00:00Z').toISOString(),
      rows: 128,
      featureCount: 20,
      startAt: new Date('2024-03-20T10:00:00Z').toISOString(),
      endAt: new Date('2024-03-25T10:00:00Z').toISOString(),
      features: ['open', 'close', 'volume']
    };

    mockGet.mockImplementation((path: string, options?: Record<string, unknown>) => {
      if (path === 'fusion/defaults') {
        return Promise.resolve({
          defaults: { horizon: '24h', lookback: '256 rows', fusionStrategy: 'late', window: '1h × 4' },
          synthetic: { maxRows: 512, noiseLevel: 0.05 }
        });
      }
      if (path === 'resources/templates') {
        return Promise.resolve({ templates: [] });
      }
      if (path === 'datasets/splits') {
        return Promise.resolve({ splits: [olderSplit, latestSplit] });
      }
      if (path.startsWith('datasets/splits/') && path.endsWith('/features')) {
        return Promise.resolve({ statistics: [], warnings: [] });
      }
      if (path === 'models') {
        return Promise.resolve({ models: [] });
      }
      if (path === 'training/monitor') {
        expect(options?.query).toEqual({ model_key: 'trend_probability' });
        return Promise.resolve({ modelKey: 'trend_probability', activeJob: null, history: [] });
      }
      throw new Error(`Unexpected path: ${path}`);
    });
    mockPost.mockResolvedValue({});

    const store = createStore();
    store.dispatch(
      setRegistry([
        { id: 'trend', name: 'trend_probability', version: 'v1', owner: 'quant', status: 'active' }
      ])
    );

    render(
      <MemoryRouter>
        <Provider store={store}>
          <JobCreationWizard />
        </Provider>
      </MemoryRouter>
    );

    const datasetSelect = await screen.findByLabelText(/Dataset ID/i);
    const displayNameInput = screen.getByLabelText(/Display name/i) as HTMLInputElement;

    const user = userEvent.setup();
    await user.clear(displayNameInput);
    await user.type(displayNameInput, 'Custom job name');
    expect(displayNameInput.value).toContain('Custom job name');

    await user.selectOptions(datasetSelect, olderSplit.id);
    expect(datasetSelect).toHaveValue(olderSplit.id);
    expect(displayNameInput.value).toContain('Custom job name');
  });

  test('refreshes templates when an update event is dispatched', async () => {
    const templatesByCall = [
      [
        {
          id: 'standard',
          name: 'Standard compute',
          description: 'Balanced CPU/memory allocation',
          resources: { cpu: 4, memoryGb: 16, gpu: 0 }
        }
      ],
      [
        {
          id: 'accelerated',
          name: 'Accelerated GPU',
          description: 'Dual GPU nodes',
          resources: { cpu: 12, memoryGb: 64, gpu: 2 }
        }
      ]
    ];
    let templateIndex = 0;

    mockGet.mockImplementation((path: string, options?: Record<string, unknown>) => {
      if (path === 'fusion/defaults') {
        return Promise.resolve({
          defaults: { horizon: '24h', lookback: '256 rows', fusionStrategy: 'late', window: '1h × 4' },
          synthetic: { maxRows: 512, noiseLevel: 0.05 }
        });
      }
      if (path === 'resources/templates') {
        const response = templatesByCall[Math.min(templateIndex, templatesByCall.length - 1)];
        templateIndex += 1;
        return Promise.resolve({ templates: response });
      }
      if (path === 'datasets/splits') {
        return Promise.resolve({ splits: [] });
      }
      if (path === 'models') {
        return Promise.resolve({ models: [] });
      }
      if (path === 'training/monitor') {
        expect(options?.query).toEqual({ model_key: 'trend_probability' });
        return Promise.resolve({ modelKey: 'trend_probability', activeJob: null, history: [] });
      }
      throw new Error(`Unexpected path: ${path}`);
    });
    mockPost.mockResolvedValue({});

    const store = createStore();
    render(
      <MemoryRouter>
        <Provider store={store}>
          <JobCreationWizard />
        </Provider>
      </MemoryRouter>
    );

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('resources/templates'));
    expect(await screen.findByText('Standard compute')).toBeInTheDocument();

    await act(async () => {
      window.dispatchEvent(new Event(RESOURCE_TEMPLATES_UPDATED_EVENT));
      await Promise.resolve();
    });

    await waitFor(() => {
      const calls = mockGet.mock.calls.filter(([path]) => path === 'resources/templates');
      expect(calls.length).toBeGreaterThanOrEqual(2);
    });
    await waitFor(() => expect(screen.getAllByText('Accelerated GPU').length).toBeGreaterThan(0));
  });

});
