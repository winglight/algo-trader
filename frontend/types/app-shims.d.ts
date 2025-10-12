declare module '@features/dashboard/types' {
  export interface OrderItem {
    id: string;
    symbol: string;
    side: 'buy' | 'sell';
    type: 'market' | 'limit' | 'stop';
    quantity: number;
    filled: number;
    price?: number;
    status: 'pending' | 'working' | 'filled' | 'cancelled' | 'rejected';
    source: string;
    updatedAt: string;
  }
}
