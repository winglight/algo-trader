import React from 'react';
import { render, screen } from '@testing-library/react';
import ProcessingLogPanel from './ProcessingLogPanel';

const entries = [
  {
    step: 'threshold-check',
    metric: 1.1,
    threshold: 1.5,
    comparison: '>=',
    passed: false,
    stage: 'risk',
    timestamp: '2024-07-10T00:01:05Z',
    details: { metricName: 'spread' }
  }
];

test('renders processing steps with threshold comparisons', () => {
  render(<ProcessingLogPanel entries={entries} status="succeeded" />);
  expect(screen.getByText('threshold-check')).toBeInTheDocument();
  expect(screen.getByText(/Metric/)).toBeInTheDocument();
  expect(screen.getByText(/Condition/)).toBeInTheDocument();
  expect(screen.getByText(/>= 1.5/)).toBeInTheDocument();
  expect(screen.getByText(/fail/)).toBeInTheDocument();
});
