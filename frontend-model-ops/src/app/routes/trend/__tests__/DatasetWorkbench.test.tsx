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

  test('renders model banner, runs compatibility checks and manages converters', async () => {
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

    const datasetResponse = {
      datasets: [
        {
          id: 'dataset-raw',
          name: 'BTC-USDT 分钟行情（原始）',
          symbol: 'BTC-USDT',
          timeframe: '5m',
          sequenceLength: 720,
          featureMode: 'tabular',
          labelType: 'regression',
          converterId: null,
          converters: [
            {
              id: 'RawForwardFill',
              label: 'RawForwardFill',
              description: '基础清洗与前向填充。',
              supportedModes: ['tabular'],
              supportsMinuteGranularity: true
            },
            {
              id: 'PatchTensorBuilder',
              label: 'PatchTensorBuilder',
              description: '生成补丁张量并注入时间索引。',
              supportedModes: ['patch'],
              supportsMinuteGranularity: true
            },
            {
              id: 'FactorTableComposer',
              label: 'FactorTableComposer',
              description: '结构化因子表，不支持分钟级模型。',
              supportedModes: ['tabular'],
              supportsMinuteGranularity: false
            }
          ],
          schema: [
            { name: 'open', type: 'float32' },
            { name: 'close', type: 'float32' },
            { name: 'volume', type: 'float32', missingRatio: 0.08 },
            { name: 'target', type: 'float32' }
          ]
        },
        {
          id: 'dataset-patch',
          name: '分钟 Patch 基准集',
          symbol: 'ETH-USDT',
          timeframe: '1m',
          sequenceLength: 2048,
          featureMode: 'patch',
          labelType: 'regression',
          converterId: 'PatchTensorBuilder',
          converters: [
            {
              id: 'PatchTensorBuilder',
              label: 'PatchTensorBuilder',
              description: '生成补丁张量。',
              supportedModes: ['patch'],
              supportsMinuteGranularity: true
            },
            {
              id: 'CalendarFeatureAugmentor',
              label: 'CalendarFeatureAugmentor',
              description: '补充节假日、交易时段等时间特征。',
              supportedModes: ['tabular', 'patch'],
              supportsMinuteGranularity: true
            }
          ],
          schema: [
            { name: 'open', type: 'float32' },
            { name: 'close', type: 'float32' },
            { name: 'volume', type: 'float32' },
            { name: 'target', type: 'float32' },
            { name: 'patch_len', type: 'int64' },
            { name: 'stride', type: 'int64' },
            { name: 'news_signal', type: 'float32', missingRatio: 0.03 }
          ],
          multiscaleBuckets: ['1m', '5m', '1h']
        }
      ]
    };

    mockGet.mockImplementation((path: string) => {
      if (path === 'models/current') {
        return Promise.resolve({ currentModel });
      }
      if (path === 'datasets/registry') {
        return Promise.resolve(datasetResponse);
      }
      throw new Error(`Unexpected path ${path}`);
    });

    render(<DatasetWorkbench />);

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('models/current'));
    await waitFor(() => expect(screen.getByText(/PatchTST 分钟级 Alpha/)).toBeInTheDocument());

    expect(screen.getByText('模型家族')).toBeInTheDocument();
    expect(screen.getByText('Patch Transformer')).toBeInTheDocument();
    const timeframeLabel = screen.getByText('输入粒度');
    expect(timeframeLabel).toBeInTheDocument();
    expect(timeframeLabel.parentElement).toHaveTextContent('输入粒度1m');

    expect(screen.getByRole('columnheader', { name: '数据集' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: '数据窗口' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: '时间粒度' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: '特征模式' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: '校验状态' })).toBeInTheDocument();

    const rawDatasetCell = await screen.findByText('BTC-USDT 分钟行情（原始）');
    const rawDatasetRow = rawDatasetCell.closest('tr');
    expect(rawDatasetRow).not.toBeNull();
    expect(within(rawDatasetRow as HTMLTableRowElement).getByText('待校验')).toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(within(rawDatasetRow as HTMLTableRowElement).getByRole('button', { name: '运行兼容性校验' }));

    await waitFor(() => expect(within(rawDatasetRow as HTMLTableRowElement).getByText('失败')).toBeInTheDocument());
    expect(within(rawDatasetRow as HTMLTableRowElement).getByText(/阻断性错误：数据集粒度 5m 低于模型需要的分钟级 1m/)).toBeInTheDocument();

    await user.click(within(rawDatasetRow as HTMLTableRowElement).getByRole('button', { name: '查看转换映射' }));
    const drawer = await screen.findByRole('complementary', { name: '数据集详情' });
    expect(within(drawer).getByText(/转换器设置/)).toBeInTheDocument();

    const converterSelect = within(drawer).getByLabelText('默认转换器') as HTMLSelectElement;
    expect(converterSelect.value).toBe('');
    const factorOption = within(converterSelect).getByText(/FactorTableComposer/);
    expect((factorOption as HTMLOptionElement).disabled).toBe(true);

    await user.click(within(rawDatasetRow as HTMLTableRowElement).getByRole('button', { name: '设置默认转换器' }));
    await waitFor(() => expect((screen.getByLabelText('默认转换器') as HTMLSelectElement).value).toBe('PatchTensorBuilder'));

    const historyList = within(drawer).getByRole('list', { name: '兼容性历史' });
    expect(within(historyList).getAllByText('失败').length).toBeGreaterThan(0);

    const featureDiffSection = within(drawer).getByText('缺少必备特征');
    expect(featureDiffSection).toBeInTheDocument();
    expect(screen.getByText('patch_len')).toBeInTheDocument();
    expect(within(drawer).getByText(/序列长度 720 小于模型要求的 1440/)).toBeInTheDocument();

    const patchDatasetCell = screen.getByText('分钟 Patch 基准集');
    const patchDatasetRow = patchDatasetCell.closest('tr') as HTMLTableRowElement;
    await user.click(within(patchDatasetRow).getByRole('button', { name: '运行兼容性校验' }));

    await waitFor(() => expect(within(patchDatasetRow).getByText('通过')).toBeInTheDocument());
    expect(within(patchDatasetRow).getByText(/已通过分钟级模型兼容性校验/)).toBeInTheDocument();
  });
});

