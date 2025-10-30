import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, test, vi } from 'vitest';

import DatasetWorkbench from '../DatasetWorkbench';

const mockGet = vi.fn();
const mockPost = vi.fn();

vi.mock('@services/api/client', () => ({
  modelOpsClient: {
    get: (...args: unknown[]) => mockGet(...args),
    post: (...args: unknown[]) => mockPost(...args)
  }
}));

describe('DatasetWorkbench', () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockPost.mockReset();
  });

  test('generates dataset splits from local cache without upload form', async () => {
    mockGet
      .mockResolvedValueOnce({
        splits: [],
        syntheticEnabled: false,
        defaults: {
          cachePath: 'data/cache/trend',
          defaultSymbol: 'ETH-USD',
          defaultInterval: '30m',
          sequenceLength: 512
        }
      })
      .mockResolvedValue({
        splits: [
          {
            id: 'train',
            symbol: 'BTC-USDT',
            interval: '1h',
            lookbackWindow: '3 bars',
            createdAt: new Date().toISOString(),
            rows: 3,
            featureCount: 12,
            startAt: new Date('2024-01-01T00:00:00Z').toISOString(),
            endAt: new Date('2024-01-01T02:00:00Z').toISOString(),
            features: ['open', 'close']
          }
        ],
        syntheticEnabled: false,
        defaults: {
          cachePath: 'data/cache/trend',
          defaultSymbol: 'ETH-USD',
          defaultInterval: '30m',
          sequenceLength: 512
        }
      });
    mockPost.mockResolvedValue({
      id: 'train',
      symbol: 'BTC-USDT',
      interval: '1h',
      lookbackWindow: '3 bars',
      createdAt: new Date().toISOString(),
      rows: 3,
      featureCount: 12,
      startAt: new Date('2024-01-01T00:00:00Z').toISOString(),
      endAt: new Date('2024-01-01T02:00:00Z').toISOString(),
      features: ['open', 'close']
    });

    render(<DatasetWorkbench />);

    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect((screen.getByLabelText(/Symbol/i) as HTMLInputElement).value).toBe('ETH-USD')
    );
    expect((screen.getByLabelText(/Interval/i) as HTMLInputElement).value).toBe('30m');
    expect((screen.getByLabelText(/Lookback \(rows\)/i) as HTMLInputElement).value).toBe('512');
    expect(screen.getByText(/No cached splits yet/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/Candle file/i)).not.toBeInTheDocument();

    const user = userEvent.setup();
    await user.clear(screen.getByLabelText(/Symbol/i));
    await user.type(screen.getByLabelText(/Symbol/i), 'BTC-USDT');
    await user.clear(screen.getByLabelText(/Interval/i));
    await user.type(screen.getByLabelText(/Interval/i), '1h');
    const lookbackInput = screen.getByLabelText(/Lookback \(rows\)/i);
    await user.clear(lookbackInput);
    await user.type(lookbackInput, '3');

    await user.click(screen.getByRole('button', { name: /Generate from local cache/i }));

    await waitFor(() => expect(mockPost).toHaveBeenCalledTimes(1));
    expect(mockPost).toHaveBeenCalledWith('datasets/splits', {
      symbol: 'BTC-USDT',
      interval: '1h',
      lookback: 3,
      split: 'train'
    });

    await waitFor(() => expect(mockGet.mock.calls.length).toBeGreaterThanOrEqual(2));
    await waitFor(() => expect(screen.getAllByText(/BTC-USDT/)).not.toHaveLength(0));
  });
});
