import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, test, vi } from 'vitest';

import DatasetWorkbench from '../DatasetWorkbench';

const mockGet = vi.fn();

vi.mock('@services/api/client', () => ({
  modelOpsClient: {
    get: (...args: unknown[]) => mockGet(...args)
  }
}));

describe('DatasetWorkbench', () => {
  beforeEach(() => {
    mockGet.mockReset();
  });

  test('renders model banner and runs compatibility checks', async () => {
    const currentModel = {
      key: 'patch-minute-alpha',
      displayName: 'PatchTST 分钟级 Alpha',
      version: 'v2.1.0',
      family: 'Patch Transformer',
      requiredTimeframe: '1m',
      minSequenceLength: 1440,
      featureModes: ['patch'],
      labelType: 'regression',
      preferredConverter: 'PatchTensorBuilder',
      allowedConverters: ['PatchTensorBuilder', 'CalendarFeatureAugmentor'],
      requiredFeatures: ['open', 'close', 'volume', 'target', 'patch_len', 'stride'],
      recommendedFeatures: ['news_signal'],
      expectedFeatureTypes: {
        open: 'float32',
        close: 'float32',
        volume: 'float32',
        target: 'float32',
        patch_len: 'int64',
        stride: 'int64'
      },
      missingValueTolerance: 0.05,
      notes: '分钟级补丁 Transformer，将自动融合日历特征。'
    };

    const datasetDefinitions = [
      {
        id: 'dataset-raw',
        symbol: 'BTC-USDT',
        interval: '5m',
        split: 'train',
        createdAt: new Date('2024-05-10T10:00:00Z').toISOString(),
        updatedAt: new Date('2024-05-10T10:00:00Z').toISOString(),
        rows: 720,
        startAt: new Date('2024-05-01T10:00:00Z').toISOString(),
        endAt: new Date('2024-05-10T09:59:00Z').toISOString()
      },
      {
        id: 'dataset-patch',
        symbol: 'ETH-USDT',
        interval: '1m',
        split: 'train',
        createdAt: new Date('2024-05-12T10:00:00Z').toISOString(),
        updatedAt: new Date('2024-05-12T10:00:00Z').toISOString(),
        rows: 2048,
        startAt: new Date('2024-05-02T10:00:00Z').toISOString(),
        endAt: new Date('2024-05-12T09:59:00Z').toISOString()
      }
    ];

    mockGet.mockImplementation((path: string) => {
      if (path === 'models/current') {
        return Promise.resolve({ currentModel });
      }
      if (path === 'model_catalog') {
        return Promise.resolve({
          models: [
            {
              key: currentModel.key,
              display_name: currentModel.displayName,
              family: currentModel.family,
              compatibility: {
                timeframes: [currentModel.requiredTimeframe],
                min_sequence_length: currentModel.minSequenceLength,
                feature_modes: currentModel.featureModes,
                label_types: [currentModel.labelType],
                supported_converters: currentModel.allowedConverters
              },
              default_converter: currentModel.preferredConverter
            }
          ],
          converters: [
            {
              id: 'PatchTensorBuilder',
              label: 'PatchTensorBuilder',
              description: '生成补丁张量。',
              output_granularity: '1m',
              supported_granularities: ['1m'],
              allowed_families: ['Patch Transformer']
            },
            {
              id: 'CalendarFeatureAugmentor',
              label: 'CalendarFeatureAugmentor',
              description: '补充节假日特征。',
              output_granularity: '1m',
              supported_granularities: ['1m']
            }
          ],
          total: 1
        });
      }
      if (path === 'datasets/splits') {
        return Promise.resolve({ datasets: datasetDefinitions });
      }
      if (path.startsWith('datasets/splits/') && path.endsWith('/features')) {
        return Promise.resolve({
          statistics: [
            { feature: 'open', mean: 1, std: 0.1, min: 0.8, max: 1.2, missingRatio: 0.01 },
            { feature: 'close', mean: 1, std: 0.1, min: 0.8, max: 1.2, missingRatio: 0.01 }
          ],
          warnings: []
        });
      }
      throw new Error(`Unexpected path ${path}`);
    });

    render(<DatasetWorkbench />);

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('models/current'));
    await waitFor(() => expect(screen.getByText(/PatchTST 分钟级 Alpha/)).toBeInTheDocument());

    expect(screen.getByRole('columnheader', { name: '数据集' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: '开始时间' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: '结束时间' })).toBeInTheDocument();

    const rawDatasetCell = await screen.findByText(/BTC-USDT/);
    const rawDatasetRow = rawDatasetCell.closest('tr');
    expect(rawDatasetRow).not.toBeNull();

    const user = userEvent.setup();
    await user.click(within(rawDatasetRow as HTMLTableRowElement).getByRole('button', { name: '运行兼容性校验' }));

    await waitFor(() => expect(within(rawDatasetRow as HTMLTableRowElement).getByText('失败')).toBeInTheDocument());

    await user.click(within(rawDatasetRow as HTMLTableRowElement).getByRole('button', { name: '查看转换映射' }));
    const drawer = await screen.findByRole('complementary', { name: '数据集详情' });
    expect(within(drawer).getByText(/转换器设置/)).toBeInTheDocument();

    const converterSelect = within(drawer).getByLabelText('默认转换器') as HTMLSelectElement;
    expect(converterSelect.value).toBe('');

    await user.click(within(rawDatasetRow as HTMLTableRowElement).getByRole('button', { name: '设置默认转换器' }));
    await waitFor(() => expect((screen.getByLabelText('默认转换器') as HTMLSelectElement).value).toBe('PatchTensorBuilder'));
  });
});
