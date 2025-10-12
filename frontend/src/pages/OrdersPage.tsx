import { type ChangeEvent, useCallback, useEffect, useMemo, useState } from 'react';
import type { OrderItem } from '@features/dashboard/types';
import OrderDetailModal from '@components/modals/OrderDetailModal';
import OrderEntryModal from '@components/modals/OrderEntryModal';
import PageHeader from './components/PageHeader';
import layoutStyles from './PageLayout.module.css';
import styles from './OrdersPage.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { cancelAllOrders, cancelOrderById, fetchOrders, submitOrder } from '@store/thunks/orders';
import {
  resetFilters,
  setIncludeDeleted,
  setPage,
  setPageSize,
  setSourceFilter,
  setStatusFilter,
  setSymbolFilter,
  resetOrderCreation
} from '@store/slices/ordersSlice';
import type { CreateOrderArgs } from '@store/thunks/orders';

const statusOptions: Array<{ value: 'all' | OrderItem['status']; label: string }> = [
  { value: 'all', label: '全部状态' },
  { value: 'working', label: '挂单' },
  { value: 'pending', label: '待触发' },
  { value: 'filled', label: '已成交' },
  { value: 'cancelled', label: '已撤销' },
  { value: 'rejected', label: '拒单' }
];

const statusLabelMap: Record<OrderItem['status'], { label: string; className: string }> = {
  working: { label: '挂单', className: styles.statusWorking },
  pending: { label: '待触发', className: styles.statusPending },
  filled: { label: '已成交', className: styles.statusFilled },
  cancelled: { label: '已撤销', className: styles.statusCancelled },
  rejected: { label: '拒单', className: styles.statusRejected }
};

const isCancellable = (order: OrderItem): boolean =>
  order.status === 'working' || order.status === 'pending';

const formatPrice = (value: number | undefined): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  if (Number.isFinite(value)) {
    return value.toFixed(2);
  }
  return value.toString();
};

const formatTimestamp = (value: string | undefined): string => {
  if (!value) {
    return '—';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return `${parsed.toLocaleDateString()} ${parsed.toLocaleTimeString()}`;
};

function OrdersPage() {
  const dispatch = useAppDispatch();
  const ordersState = useAppSelector((state) => state.orders);
  const symbols = useAppSelector((state) => state.market.symbols);
  const selectedSymbol = useAppSelector((state) => state.market.selectedSymbol);
  const [symbolInput, setSymbolInput] = useState(ordersState.filters.symbol);
  const [sourceInput, setSourceInput] = useState(ordersState.filters.source);
  const [orderEntryOpen, setOrderEntryOpen] = useState(false);
  const [orderEntrySymbol, setOrderEntrySymbol] = useState('');
  const [inspectedOrder, setInspectedOrder] = useState<OrderItem | null>(null);

  useEffect(() => {
    if (ordersState.status === 'idle') {
      void dispatch(fetchOrders());
    }
  }, [dispatch, ordersState.status]);

  useEffect(() => {
    setSymbolInput(ordersState.filters.symbol);
  }, [ordersState.filters.symbol]);

  useEffect(() => {
    setSourceInput(ordersState.filters.source);
  }, [ordersState.filters.source]);

  useEffect(() => {
    if (!orderEntryOpen) {
      return;
    }
    if (ordersState.createStatus === 'succeeded') {
      setOrderEntryOpen(false);
      setOrderEntrySymbol('');
      dispatch(resetOrderCreation());
      void dispatch(fetchOrders({ page: ordersState.page }));
    }
  }, [dispatch, orderEntryOpen, ordersState.createStatus, ordersState.page]);

  const totalPages = useMemo(() => {
    if (ordersState.pageSize <= 0) {
      return 1;
    }
    const computed = Math.ceil(ordersState.total / ordersState.pageSize);
    if (computed > 0) {
      return computed;
    }
    return ordersState.hasNext ? ordersState.page + 1 : Math.max(ordersState.page, 1);
  }, [ordersState.total, ordersState.pageSize, ordersState.hasNext, ordersState.page]);

  const handleRefresh = useCallback(() => {
    void dispatch(fetchOrders({ page: ordersState.page }));
  }, [dispatch, ordersState.page]);

  const handleStatusChange = useCallback(
    (event: ChangeEvent<HTMLSelectElement>) => {
      const nextValue = event.target.value as 'all' | OrderItem['status'];
      dispatch(setStatusFilter(nextValue === 'all' ? [] : [nextValue]));
      void dispatch(fetchOrders({ page: 1 }));
    },
    [dispatch]
  );

  const handleApplyFilters = useCallback(() => {
    dispatch(setSymbolFilter(symbolInput.trim()));
    dispatch(setSourceFilter(sourceInput.trim()));
    void dispatch(fetchOrders({ page: 1 }));
  }, [dispatch, symbolInput, sourceInput]);

  const handleResetFilters = useCallback(() => {
    dispatch(resetFilters());
    setSymbolInput('');
    setSourceInput('');
    void dispatch(fetchOrders({ page: 1 }));
  }, [dispatch]);

  const handleIncludeDeletedChange = useCallback(
    (event: ChangeEvent<HTMLInputElement>) => {
      dispatch(setIncludeDeleted(event.target.checked));
      void dispatch(fetchOrders({ page: 1 }));
    },
    [dispatch]
  );

  const handlePageChange = useCallback(
    (nextPage: number) => {
      if (nextPage < 1) {
        return;
      }
      dispatch(setPage(nextPage));
      void dispatch(fetchOrders({ page: nextPage }));
    },
    [dispatch]
  );

  const handlePageSizeChange = useCallback(
    (event: ChangeEvent<HTMLSelectElement>) => {
      const nextSize = Number(event.target.value);
      if (!Number.isFinite(nextSize) || nextSize <= 0) {
        return;
      }
      dispatch(setPageSize(nextSize));
      void dispatch(fetchOrders({ page: 1, pageSize: nextSize }));
    },
    [dispatch]
  );

  const handleCancelOrder = useCallback(
    (order: OrderItem) => {
      void dispatch(cancelOrderById({ id: order.id }));
    },
    [dispatch]
  );

  const handleCancelAll = useCallback(() => {
    dispatch(cancelAllOrders(undefined))
      .unwrap()
      .then(() => {
        void dispatch(fetchOrders({ page: 1 }));
      })
      .catch(() => {
        // error state handled via slice
      });
  }, [dispatch]);

  const handleOpenOrderEntry = useCallback(() => {
    dispatch(resetOrderCreation());
    const fallbackSymbol = selectedSymbol ?? symbols[0]?.symbol ?? '';
    setOrderEntrySymbol(fallbackSymbol);
    setOrderEntryOpen(true);
  }, [dispatch, selectedSymbol, symbols]);

  const handleCloseOrderEntry = useCallback(() => {
    setOrderEntryOpen(false);
    setOrderEntrySymbol('');
    dispatch(resetOrderCreation());
  }, [dispatch]);

  const handleSubmitOrder = useCallback(
    (payload: CreateOrderArgs) => {
      void dispatch(submitOrder(payload));
    },
    [dispatch]
  );

  const appliedStatus = ordersState.filters.status.length ? ordersState.filters.status[0] : 'all';
  const isLoading = ordersState.status === 'loading';
  const orderCreationError = ordersState.createError ?? null;

  return (
    <div className={layoutStyles.page}>
      <PageHeader
        title="订单管理"
        description="查看并管理实时委托，支持过滤、批量撤单与状态监控。"
        actions={[
          {
            label: '下单',
            variant: 'primary',
            onClick: handleOpenOrderEntry
          },
          {
            label: '刷新数据',
            variant: 'outline',
            onClick: handleRefresh,
            disabled: isLoading
          },
          {
            label: ordersState.bulkCancelStatus === 'loading' ? '撤单中…' : '批量撤单',
            variant: 'primary',
            onClick: handleCancelAll,
            disabled: isLoading || ordersState.bulkCancelStatus === 'loading'
          }
        ]}
      />

      <div className={styles.pageContent}>
        <div className={styles.toolbar}>
          <div className={styles.filters}>
            <div className={styles.filterField}>
              <label className={styles.filterLabel} htmlFor="statusFilter">
                订单状态
              </label>
              <select
                id="statusFilter"
                className={styles.select}
                value={appliedStatus}
                onChange={handleStatusChange}
                disabled={isLoading}
              >
                {statusOptions.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </div>

            <div className={styles.filterField}>
              <label className={styles.filterLabel} htmlFor="symbolFilter">
                合约代码
              </label>
              <input
                id="symbolFilter"
                className={styles.input}
                value={symbolInput}
                placeholder="如：ESM4"
                onChange={(event) => setSymbolInput(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') {
                    handleApplyFilters();
                  }
                }}
              />
            </div>

            <div className={styles.filterField}>
              <label className={styles.filterLabel} htmlFor="sourceFilter">
                来源/策略
              </label>
              <input
                id="sourceFilter"
                className={styles.input}
                value={sourceInput}
                placeholder="策略名称或来源"
                onChange={(event) => setSourceInput(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') {
                    handleApplyFilters();
                  }
                }}
              />
            </div>

            <label className={styles.checkboxRow} htmlFor="includeDeleted">
              <input
                id="includeDeleted"
                type="checkbox"
                checked={ordersState.filters.includeDeleted}
                onChange={handleIncludeDeletedChange}
                disabled={isLoading}
              />
              包含已删除
            </label>

            <button
              type="button"
              className={`${styles.button} ${styles.ghostButton}`}
              onClick={handleApplyFilters}
              disabled={isLoading}
            >
              应用筛选
            </button>
            <button
              type="button"
              className={`${styles.button} ${styles.ghostButton}`}
              onClick={handleResetFilters}
              disabled={isLoading}
            >
              重置
            </button>
          </div>
          <div className={styles.metaGroup}>
            <span className={styles.metaItem}>共 {ordersState.total} 笔</span>
            {ordersState.lastUpdated ? (
              <span className={styles.metaItem}>上次同步：{formatTimestamp(ordersState.lastUpdated)}</span>
            ) : null}
          </div>
        </div>

        {ordersState.error ? <div className={styles.errorBanner}>{ordersState.error}</div> : null}
        {ordersState.bulkCancelStatus === 'failed' && ordersState.bulkCancelError ? (
          <div className={styles.errorBanner}>{ordersState.bulkCancelError}</div>
        ) : null}
        {orderCreationError ? <div className={styles.errorBanner}>{orderCreationError}</div> : null}

        <div className={styles.tableWrapper}>
          <table className={styles.table}>
            <thead>
              <tr>
                <th>订单号</th>
                <th>合约</th>
                <th>方向</th>
                <th>类型</th>
                <th>数量</th>
                <th>成交</th>
                <th>价格</th>
                <th>状态</th>
                <th>来源</th>
                <th>更新时间</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {isLoading && ordersState.items.length === 0 ? (
                <tr>
                  <td colSpan={11} className={styles.emptyCell}>
                    正在加载订单数据…
                  </td>
                </tr>
              ) : null}
              {!isLoading && ordersState.items.length === 0 ? (
                <tr>
                  <td colSpan={11} className={styles.emptyCell}>
                    暂无符合条件的订单记录。
                  </td>
                </tr>
              ) : null}
              {ordersState.items.map((order) => {
                const statusInfo = statusLabelMap[order.status];
                const cancelling = ordersState.cancellingIds.includes(order.id);
                return (
                  <tr key={order.id} className={styles.tableRow}>
                    <td>{order.id}</td>
                    <td>{order.symbol}</td>
                    <td>{order.side === 'buy' ? '买入' : '卖出'}</td>
                    <td>{order.type.toUpperCase()}</td>
                    <td>{order.quantity}</td>
                    <td>{order.filled}</td>
                    <td>{formatPrice(order.price)}</td>
                    <td>
                      <span className={`${styles.statusTag} ${statusInfo.className}`}>{statusInfo.label}</span>
                    </td>
                    <td>{order.source}</td>
                    <td>{formatTimestamp(order.updatedAt)}</td>
                    <td>
                      <div className={styles.rowActions}>
                        <button
                          type="button"
                          className={`${styles.button} ${styles.ghostButton}`}
                          onClick={() => setInspectedOrder(order)}
                        >
                          详情
                        </button>
                        <button
                          type="button"
                          className={`${styles.button} ${styles.dangerButton}`}
                          onClick={() => handleCancelOrder(order)}
                          disabled={!isCancellable(order) || cancelling}
                        >
                          {cancelling ? '撤单中…' : '撤单'}
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>

        <div className={styles.pagination}>
          <div className={styles.paginationInfo}>第 {ordersState.page} / {totalPages} 页</div>
          <div className={styles.paginationControls}>
            <button
              type="button"
              className={`${styles.button} ${styles.ghostButton}`}
              onClick={() => handlePageChange(ordersState.page - 1)}
              disabled={ordersState.page <= 1 || isLoading}
            >
              上一页
            </button>
            <button
              type="button"
              className={`${styles.button} ${styles.ghostButton}`}
              onClick={() => handlePageChange(ordersState.page + 1)}
              disabled={!ordersState.hasNext || isLoading}
            >
              下一页
            </button>
            <select
              className={styles.select}
              value={ordersState.pageSize}
              onChange={handlePageSizeChange}
              disabled={isLoading}
            >
              {[10, 25, 50, 100].map((size) => (
                <option key={size} value={size}>
                  每页 {size} 条
                </option>
              ))}
            </select>
          </div>
        </div>
      </div>
      <OrderEntryModal
        open={orderEntryOpen}
        symbols={symbols}
        defaultSymbol={orderEntrySymbol || selectedSymbol || symbols[0]?.symbol}
        submitting={ordersState.createStatus === 'loading'}
        error={orderCreationError}
        onSubmit={handleSubmitOrder}
        onClose={handleCloseOrderEntry}
      />
      <OrderDetailModal
        open={Boolean(inspectedOrder)}
        order={inspectedOrder}
        onClose={() => setInspectedOrder(null)}
      />
    </div>
  );
}

export default OrdersPage;
