import { useEffect, useState } from 'react';
import PageHeader from '../components/PageHeader';
import { listPnLCalendarTrades, type PnLCalendarTrade } from '@services/pnlCalendarApi';
import { useAppSelector } from '@store/hooks';
import layoutStyles from '../PageLayout.module.css';
import styles from './PnLCalendarPage.module.css';

function PnLCalendarPage() {
  const token = useAppSelector((state) => state.auth.token);
  const [allTrades, setAllTrades] = useState<PnLCalendarTrade[]>([]);
  const [filteredTrades, setFilteredTrades] = useState<PnLCalendarTrade[]>([]);

  useEffect(() => {
    let active = true;

    if (!token) {
      setAllTrades([]);
      setFilteredTrades([]);
      return () => {
        active = false;
      };
    }

    listPnLCalendarTrades(token)
      .then((trades) => {
        if (!active) {
          return;
        }
        setAllTrades(trades);
        setFilteredTrades(trades);
      })
      .catch(() => {
        if (!active) {
          return;
        }
        setAllTrades([]);
        setFilteredTrades([]);
      });

    return () => {
      active = false;
    };
  }, [token]);

  return (
    <div className={layoutStyles.page}>
      <PageHeader
        title="PnL 日历"
        description="按日聚合展示账户与策略的盈亏表现，支持查看波动区间与关键标注。"
      />
      <section className={styles.summaryGrid}>
        <article className={styles.summaryCard}>
          <span className={styles.summaryLabel}>本月累计</span>
          <strong className={styles.summaryValue}>+0.00%</strong>
          <span className={styles.summaryFootnote}>等待接入实时结算数据</span>
        </article>
        <article className={styles.summaryCard}>
          <span className={styles.summaryLabel}>最大回撤</span>
          <strong className={styles.summaryValue}>—</strong>
          <span className={styles.summaryFootnote}>需要策略级别维度</span>
        </article>
        <article className={styles.summaryCard}>
          <span className={styles.summaryLabel}>最佳交易日</span>
          <strong className={styles.summaryValue}>—</strong>
          <span className={styles.summaryFootnote}>等待日度盈亏聚合</span>
        </article>
      </section>
      <section className={styles.calendarCard}>
        <div className={styles.calendarHeader}>
          <div>
            <h2 className={styles.calendarTitle}>日历视图</h2>
            <p className={styles.calendarSubtitle}>展示盈亏强弱与交易事件分布。</p>
          </div>
          <button type="button" className={styles.actionButton} disabled>
            配置筛选
          </button>
        </div>
        <div
          className={styles.calendarPlaceholder}
          data-trade-count={filteredTrades.length}
          data-total-trades={allTrades.length}
        >
          <span>暂无日历数据，请稍后再试。</span>
        </div>
      </section>
    </div>
  );
}

export default PnLCalendarPage;
