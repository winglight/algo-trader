import React from 'react';
import { render, screen } from '@testing-library/react';
import SignalTimelinePanel from './SignalTimelinePanel';

const entries = [
  {
    stage: 'entry',
    side: 'BUY',
    quantity: 3,
    timestamp: '2024-07-10T00:01:00Z',
    risk: { score: 'high' },
    notes: 'entered on momentum'
  }
];

test('renders staged signals with quantities and risk hints', () => {
  render(<SignalTimelinePanel entries={entries} status="succeeded" />);
  expect(screen.getByText('entry')).toBeInTheDocument();
  expect(screen.getByText('BUY')).toBeInTheDocument();
  expect(screen.getByText(/qty 3/)).toBeInTheDocument();
  expect(screen.getByText(/score: high/)).toBeInTheDocument();
  expect(screen.getByText(/entered on momentum/)).toBeInTheDocument();
});
