import React from 'react';
import { render, screen } from '@testing-library/react';
import SubscriptionStatusPanel from './SubscriptionStatusPanel';

const entries = [
  {
    symbol: 'ES',
    interval: '1m',
    subscribedAt: '2024-07-10T00:00:00Z',
    refreshedAt: '2024-07-10T00:00:30Z'
  }
];

test('renders subscription status entries with interval and timestamps', () => {
  render(
    <SubscriptionStatusPanel
      entries={entries}
      status="succeeded"
      refreshedAt="2024-07-10T00:00:40Z"
    />
  );
  expect(screen.getByText('ES')).toBeInTheDocument();
  expect(screen.getByText(/1m timeframe/)).toBeInTheDocument();
  expect(screen.getByText(/Refreshed/)).toBeInTheDocument();
  expect(screen.getByText(/Subscribed/)).toBeInTheDocument();
  expect(screen.getByText(/Updated 2024-07-10T00:00:40Z/)).toBeInTheDocument();
});
