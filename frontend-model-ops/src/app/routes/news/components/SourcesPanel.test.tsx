import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, test, vi } from 'vitest';

import SourcesPanel from './SourcesPanel';

const mockUpdateNewsSources = vi.fn();
const mockTestNewsSource = vi.fn();

vi.mock('../../../../services/newsService', () => ({
  updateNewsSources: (...args: unknown[]) => mockUpdateNewsSources(...args),
  testNewsSource: (...args: unknown[]) => mockTestNewsSource(...args)
}));

describe('SourcesPanel', () => {
  test('updates source enabled state and renders test summary', async () => {
    mockUpdateNewsSources.mockResolvedValue({
      sources: [
        {
          source_id: 'ib-primary',
          type: 'ib',
          enabled: false,
          schedule: { interval_seconds: 300 },
          params: {},
          runtime_status: {
            last_run_at: null,
            last_success_at: null,
            last_error: null,
            last_error_class: null,
            last_items_count: 0,
            last_ingested_count: 0,
            last_latency_ms: 0,
            avg_latency_ms: 0,
            total_runs: 0,
            total_errors: 0,
            empty_runs: 0,
            healthy: true
          },
          interval_seconds: 300,
          name: 'ib-primary'
        }
      ]
    });
    mockTestNewsSource.mockResolvedValue({
      source_id: 'ib-primary',
      source_type: 'ib',
      status: 'success',
      message: 'ok',
      fetched_count: 2,
      ingested_count: 0,
      latency_ms: 12,
      diagnostics: {},
      runtime_status: {
        last_run_at: new Date().toISOString(),
        last_success_at: new Date().toISOString(),
        last_error: null,
        last_error_class: null,
        last_items_count: 2,
        last_ingested_count: 0,
        last_latency_ms: 12,
        avg_latency_ms: 12,
        total_runs: 1,
        total_errors: 0,
        empty_runs: 0,
        healthy: true
      },
      samples: []
    });

    const onSourcesUpdated = vi.fn();
    const onRefresh = vi.fn().mockResolvedValue(undefined);

    render(
      <SourcesPanel
        sources={[
          {
            source_id: 'ib-primary',
            type: 'ib',
            enabled: true,
            schedule: { interval_seconds: 300 },
            params: {},
            runtime_status: {
              last_run_at: null,
              last_success_at: null,
              last_error: null,
              last_error_class: null,
              last_items_count: 0,
              last_ingested_count: 0,
              last_latency_ms: 0,
              avg_latency_ms: 0,
              total_runs: 0,
              total_errors: 0,
              empty_runs: 0,
              healthy: true
            },
            interval_seconds: 300,
            name: 'ib-primary'
          }
        ]}
        loading={false}
        error={null}
        onRefresh={onRefresh}
        onSourcesUpdated={onSourcesUpdated}
      />
    );

    const user = userEvent.setup();

    const saveButton = screen.getByRole('button', { name: 'Save changes' });
    expect(saveButton).toBeDisabled();

    await user.click(screen.getByRole('checkbox'));
    expect(saveButton).toBeEnabled();

    await user.click(saveButton);

    await waitFor(() => expect(mockUpdateNewsSources).toHaveBeenCalledTimes(1));
    expect(onSourcesUpdated).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole('button', { name: 'Test' }));
    await waitFor(() => expect(mockTestNewsSource).toHaveBeenCalledTimes(1));

    expect(screen.getByText(/ib-primary: success/i)).toBeInTheDocument();
  });
});
