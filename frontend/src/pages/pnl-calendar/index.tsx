import { Fragment, useEffect, useMemo, useRef, useState } from 'react';
import clsx from 'clsx';
import PageHeader from '../components/PageHeader';
import { listPnLCalendarTrades, type PnLCalendarTrade } from '@services/pnlCalendarApi';
import { useAppSelector } from '@store/hooks';
import layoutStyles from '../PageLayout.module.css';
import styles from './PnLCalendarPage.module.css';
import Modal from '@components/modals/Modal';
import { formatDateKey, getMonthLayout } from '@features/strategies/utils/dateAggregation';

const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

interface MergedTradeGroup {
  key: string;
  date: string;
  symbol: string;
  side: 'Long' | 'Short';
  tradeTimes: number;
  netPnl: number;
  winCount: number;
  absPnl: number;
  trades: PnLCalendarTrade[];
}

interface DayAggregate {
  date: string;
  netPnl: number;
  tradeCount: number;
  symbolCount: number;
  winRate: number | null;
  roi: number | null;
  trades: PnLCalendarTrade[];
  groups: MergedTradeGroup[];
}

interface WeekSummary {
  netPnl: number;
  tradeCount: number;
  symbolCount: number;
  winRate: number | null;
  roi: number | null;
}

const formatPnlValue = (value: number): string => {
  const formatter = new Intl.NumberFormat('zh-CN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  });
  const sign = value > 0 ? '+' : '';
  return `${sign}${formatter.format(value)}`;
};

const formatPercent = (value: number | null): string => {
  if (value === null) {
    return '—';
  }
  const percent = value * 100;
  return `${percent.toFixed(1)}%`;
};

const formatDateTime = (value?: string | null): string => {
  if (!value) {
    return '—';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.valueOf())) {
    return value;
  }
  return parsed.toLocaleString('zh-CN', { hour12: false });
};

const parseDateKey = (value: string): Date | null => {
  const parsed = new Date(`${value}T00:00:00`);
  return Number.isNaN(parsed.valueOf()) ? null : parsed;
};

const buildMonthWeeks = (year: number, monthIndex: number): (string | null)[][] => {
  const { leadingWeekday, totalDays } = getMonthLayout(year, monthIndex);
  const cells: (string | null)[] = [];
  for (let index = 0; index < leadingWeekday; index += 1) {
    cells.push(null);
  }
  for (let day = 1; day <= totalDays; day += 1) {
    const dateKey = formatDateKey(new Date(year, monthIndex, day));
    cells.push(dateKey);
  }
  const trailing = (7 - (cells.length % 7 || 7)) % 7;
  for (let index = 0; index < trailing; index += 1) {
    cells.push(null);
  }
  const weeks: (string | null)[][] = [];
  for (let index = 0; index < cells.length; index += 7) {
    weeks.push(cells.slice(index, index + 7));
  }
  return weeks;
};

const buildWeekSummary = (dates: (string | null)[], dayMap: Map<string, DayAggregate>): WeekSummary => {
  let netPnl = 0;
  let tradeCount = 0;
  let winCount = 0;
  let absPnl = 0;
  const symbols = new Set<string>();

  for (const date of dates) {
    if (!date) {
      continue;
    }
    const day = dayMap.get(date);
    if (!day) {
      continue;
    }
    netPnl += day.netPnl;
    tradeCount += day.tradeCount;
    winCount += day.trades.filter((trade) => trade.FifoPnlRealized > 0).length;
    absPnl += day.trades.reduce((sum, trade) => sum + Math.abs(trade.FifoPnlRealized ?? 0), 0);
    day.trades.forEach((trade) => symbols.add(trade.Symbol));
  }

  const winRate = tradeCount ? winCount / tradeCount : null;
  const roi = absPnl ? netPnl / absPnl : null;

  return {
    netPnl,
    tradeCount,
    symbolCount: symbols.size,
    winRate,
    roi
  };
};

function PnLCalendarPage() {
  const token = useAppSelector((state) => state.auth.token);
  const [allTrades, setAllTrades] = useState<PnLCalendarTrade[]>([]);
  const [filteredTrades, setFilteredTrades] = useState<PnLCalendarTrade[]>([]);
  const [selectedDate, setSelectedDate] = useState<string | null>(null);
  const [detailGroupKey, setDetailGroupKey] = useState<string | null>(null);
  const [monthAnchor, setMonthAnchor] = useState<Date>(() => new Date());
  const monthLockedRef = useRef(false);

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

  const { dayMap, tradeDates } = useMemo(() => {
    const groupMap = new Map<string, MergedTradeGroup>();
    const dayStore = new Map<
      string,
      DayAggregate & { symbolSet: Set<string>; winCount: number; absPnl: number }
    >();

    filteredTrades.forEach((trade) => {
      if (!trade.TradeDate) {
        return;
      }
      const date = trade.TradeDate;
      const symbol = trade.Symbol || '—';
      const key = `${date}__${symbol}`;
      const pnl = trade.FifoPnlRealized ?? 0;
      const side = trade['Buy/Sell'] === 'Buy' ? 'Long' : 'Short';

      let group = groupMap.get(key);
      if (!group) {
        group = {
          key,
          date,
          symbol,
          side,
          tradeTimes: 0,
          netPnl: 0,
          winCount: 0,
          absPnl: 0,
          trades: []
        };
        groupMap.set(key, group);
      }

      group.tradeTimes += 1;
      group.netPnl += pnl;
      group.winCount += pnl > 0 ? 1 : 0;
      group.absPnl += Math.abs(pnl);
      group.trades.push(trade);

      let day = dayStore.get(date);
      if (!day) {
        day = {
          date,
          netPnl: 0,
          tradeCount: 0,
          symbolCount: 0,
          winRate: null,
          roi: null,
          trades: [],
          groups: [],
          symbolSet: new Set<string>(),
          winCount: 0,
          absPnl: 0
        };
        dayStore.set(date, day);
      }

      day.netPnl += pnl;
      day.tradeCount += 1;
      day.winCount += pnl > 0 ? 1 : 0;
      day.absPnl += Math.abs(pnl);
      day.trades.push(trade);
      day.symbolSet.add(symbol);
    });

    for (const group of groupMap.values()) {
      const day = dayStore.get(group.date);
      if (day) {
        day.groups.push(group);
      }
    }

    const dayMapFinal = new Map<string, DayAggregate>();
    for (const [date, day] of dayStore.entries()) {
      dayMapFinal.set(date, {
        date,
        netPnl: day.netPnl,
        tradeCount: day.tradeCount,
        symbolCount: day.symbolSet.size,
        winRate: day.tradeCount ? day.winCount / day.tradeCount : null,
        roi: day.absPnl ? day.netPnl / day.absPnl : null,
        trades: day.trades,
        groups: day.groups.sort((a, b) => b.netPnl - a.netPnl)
      });
    }

    const tradeDates = Array.from(dayMapFinal.keys()).sort();

    return {
      dayMap: dayMapFinal,
      tradeDates
    };
  }, [filteredTrades]);

  useEffect(() => {
    if (monthLockedRef.current) {
      return;
    }
    if (tradeDates.length === 0) {
      return;
    }
    const lastTradeDate = tradeDates[tradeDates.length - 1];
    const parsed = parseDateKey(lastTradeDate);
    if (parsed) {
      setMonthAnchor(parsed);
    }
  }, [tradeDates]);

  const monthYear = monthAnchor.getFullYear();
  const monthIndex = monthAnchor.getMonth();
  const monthLabel = `${monthYear}-${String(monthIndex + 1).padStart(2, '0')}`;
  const monthWeeks = useMemo(() => buildMonthWeeks(monthYear, monthIndex), [monthYear, monthIndex]);

  const monthSummary = useMemo(() => {
    let netPnl = 0;
    let tradeCount = 0;
    let winCount = 0;
    let absPnl = 0;
    const symbols = new Set<string>();

    for (const [date, day] of dayMap.entries()) {
      if (!date.startsWith(monthLabel)) {
        continue;
      }
      netPnl += day.netPnl;
      tradeCount += day.tradeCount;
      winCount += day.trades.filter((trade) => trade.FifoPnlRealized > 0).length;
      absPnl += day.trades.reduce((sum, trade) => sum + Math.abs(trade.FifoPnlRealized ?? 0), 0);
      day.trades.forEach((trade) => symbols.add(trade.Symbol));
    }

    return {
      netPnl,
      tradeCount,
      symbolCount: symbols.size,
      winRate: tradeCount ? winCount / tradeCount : null,
      roi: absPnl ? netPnl / absPnl : null
    };
  }, [dayMap, monthLabel]);

  const selectedDay = selectedDate ? dayMap.get(selectedDate) : null;

  const selectedGroup = useMemo(() => {
    if (!detailGroupKey || !selectedDay) {
      return null;
    }
    return selectedDay.groups.find((group) => group.key === detailGroupKey) ?? null;
  }, [detailGroupKey, selectedDay]);

  const tradeDateIndex = selectedDate ? tradeDates.indexOf(selectedDate) : -1;
  const previousTradeDate = tradeDateIndex > 0 ? tradeDates[tradeDateIndex - 1] : null;
  const nextTradeDate = tradeDateIndex >= 0 && tradeDateIndex < tradeDates.length - 1 ? tradeDates[tradeDateIndex + 1] : null;

  const handleSelectDate = (date: string) => {
    setSelectedDate(date);
    setDetailGroupKey(null);
  };

  const handleCloseModal = () => {
    setSelectedDate(null);
    setDetailGroupKey(null);
  };

  const handleNavigateMonth = (offset: number) => {
    const newDate = new Date(monthYear, monthIndex + offset, 1);
    setMonthAnchor(newDate);
    monthLockedRef.current = true;
  };

  return (
    <div className={layoutStyles.page}>
      <PageHeader
        title="PnL 日历"
        description="按日聚合展示账户与策略的盈亏表现，支持查看波动区间与关键标注。"
      />
      <section className={styles.summaryGrid}>
        <article className={styles.summaryCard}>
          <span className={styles.summaryLabel}>月份净盈亏</span>
          <strong
            className={clsx(styles.summaryValue, {
              [styles.positive]: monthSummary.netPnl > 0,
              [styles.negative]: monthSummary.netPnl < 0
            })}
          >
            {formatPnlValue(monthSummary.netPnl)}
          </strong>
          <span className={styles.summaryFootnote}>{monthLabel} 汇总</span>
        </article>
        <article className={styles.summaryCard}>
          <span className={styles.summaryLabel}>交易笔数 / 标的数</span>
          <strong className={styles.summaryValue}>
            {monthSummary.tradeCount} / {monthSummary.symbolCount}
          </strong>
          <span className={styles.summaryFootnote}>统计当月成交记录</span>
        </article>
        <article className={styles.summaryCard}>
          <span className={styles.summaryLabel}>胜率</span>
          <strong className={styles.summaryValue}>{formatPercent(monthSummary.winRate)}</strong>
          <span className={styles.summaryFootnote}>正收益订单占比</span>
        </article>
        <article className={styles.summaryCard}>
          <span className={styles.summaryLabel}>ROI</span>
          <strong className={styles.summaryValue}>{formatPercent(monthSummary.roi)}</strong>
          <span className={styles.summaryFootnote}>净盈亏 / 总波动</span>
        </article>
      </section>
      <section className={styles.calendarCard}>
        <div className={styles.calendarHeader}>
          <div>
            <h2 className={styles.calendarTitle}>日历视图</h2>
            <p className={styles.calendarSubtitle}>展示盈亏强弱与交易事件分布。</p>
          </div>
          <div className={styles.calendarActions}>
            <button type="button" className={styles.navButton} onClick={() => handleNavigateMonth(-1)}>
              ← 上个月
            </button>
            <button type="button" className={styles.navButton} onClick={() => handleNavigateMonth(1)}>
              下个月 →
            </button>
          </div>
        </div>
        <div className={styles.calendarGrid} role="grid">
          {WEEKDAYS.map((day) => (
            <div key={day} className={styles.calendarHeaderCell} role="columnheader">
              {day}
            </div>
          ))}
          <div className={styles.calendarHeaderCell} role="columnheader">
            周汇总
          </div>
          {monthWeeks.map((week, weekIndex) => {
            const summary = buildWeekSummary(week, dayMap);
            return (
              <Fragment key={`week-${weekIndex}`}>
                {week.map((date, dayIndex) => {
                  if (!date) {
                    return <div key={`empty-${weekIndex}-${dayIndex}`} className={styles.emptyCell} />;
                  }
                  const dayData = dayMap.get(date);
                  const dayNumber = Number(date.slice(-2));
                  const hasTrades = Boolean(dayData && dayData.tradeCount > 0);
                  const cellContent = (
                    <>
                      <div className={styles.dayHeader}>
                        <span className={styles.dayNumber}>{dayNumber}</span>
                        {hasTrades ? <span className={styles.dayBadge}>有交易</span> : null}
                      </div>
                      <div
                        className={clsx(styles.dayPnl, {
                          [styles.positive]: dayData && dayData.netPnl > 0,
                          [styles.negative]: dayData && dayData.netPnl < 0
                        })}
                      >
                        {dayData ? formatPnlValue(dayData.netPnl) : '—'}
                      </div>
                      <div className={styles.dayMeta}>笔数 / 标的：{dayData ? `${dayData.tradeCount} / ${dayData.symbolCount}` : '—'}</div>
                      <div className={styles.dayMeta}>胜率：{dayData ? formatPercent(dayData.winRate) : '—'}</div>
                      <div className={styles.dayMeta}>ROI：{dayData ? formatPercent(dayData.roi) : '—'}</div>
                    </>
                  );

                  if (!hasTrades) {
                    return (
                      <div key={date} className={clsx(styles.dayCell, styles.dayCellInactive)}>
                        {cellContent}
                      </div>
                    );
                  }

                  return (
                    <button
                      key={date}
                      type="button"
                      className={clsx(styles.dayCell, styles.dayCellActive)}
                      onClick={() => handleSelectDate(date)}
                    >
                      {cellContent}
                    </button>
                  );
                })}
                <div className={styles.weekSummaryCell}>
                  <div className={styles.weekSummaryTitle}>周汇总</div>
                  <div
                    className={clsx(styles.weekSummaryValue, {
                      [styles.positive]: summary.netPnl > 0,
                      [styles.negative]: summary.netPnl < 0
                    })}
                  >
                    {summary.tradeCount ? formatPnlValue(summary.netPnl) : '—'}
                  </div>
                  <div className={styles.weekSummaryMeta}>笔数 / 标的：{summary.tradeCount ? `${summary.tradeCount} / ${summary.symbolCount}` : '—'}</div>
                  <div className={styles.weekSummaryMeta}>胜率：{summary.tradeCount ? formatPercent(summary.winRate) : '—'}</div>
                  <div className={styles.weekSummaryMeta}>ROI：{summary.tradeCount ? formatPercent(summary.roi) : '—'}</div>
                </div>
              </Fragment>
            );
          })}
        </div>
      </section>
      <Modal
        open={Boolean(selectedDate)}
        title={selectedDate ? `${selectedDate} Trade Detail` : 'Trade Detail'}
        subtitle={selectedDay ? `净盈亏 ${formatPnlValue(selectedDay.netPnl)} · 交易 ${selectedDay.tradeCount} 笔` : undefined}
        onClose={handleCloseModal}
        size="lg"
        headerActions={
          <div className={styles.modalNav}>
            <button
              type="button"
              className={styles.modalNavButton}
              onClick={() => previousTradeDate && handleSelectDate(previousTradeDate)}
              disabled={!previousTradeDate}
            >
              ← 前一交易日
            </button>
            <button
              type="button"
              className={styles.modalNavButton}
              onClick={() => nextTradeDate && handleSelectDate(nextTradeDate)}
              disabled={!nextTradeDate}
            >
              后一交易日 →
            </button>
          </div>
        }
      >
        {selectedDay ? (
          <div className={styles.modalContent}>
            <div className={styles.modalSummary}>
              <div className={styles.modalSummaryItem}>
                <span>净盈亏</span>
                <strong className={clsx({
                  [styles.positive]: selectedDay.netPnl > 0,
                  [styles.negative]: selectedDay.netPnl < 0
                })}>
                  {formatPnlValue(selectedDay.netPnl)}
                </strong>
              </div>
              <div className={styles.modalSummaryItem}>
                <span>交易笔数 / 标的</span>
                <strong>{selectedDay.tradeCount} / {selectedDay.symbolCount}</strong>
              </div>
              <div className={styles.modalSummaryItem}>
                <span>胜率</span>
                <strong>{formatPercent(selectedDay.winRate)}</strong>
              </div>
              <div className={styles.modalSummaryItem}>
                <span>ROI</span>
                <strong>{formatPercent(selectedDay.roi)}</strong>
              </div>
            </div>
            {selectedGroup ? (
              <div className={styles.detailSection}>
                <div className={styles.detailHeader}>
                  <div>
                    <h3 className={styles.detailTitle}>
                      {selectedGroup.symbol} · {selectedGroup.side}
                    </h3>
                    <p className={styles.detailSubtitle}>
                      合并 {selectedGroup.tradeTimes} 笔，净盈亏 {formatPnlValue(selectedGroup.netPnl)}
                    </p>
                  </div>
                  <button
                    type="button"
                    className={styles.linkButton}
                    onClick={() => setDetailGroupKey(null)}
                  >
                    返回合并列表
                  </button>
                </div>
                <div className={styles.tableWrapper}>
                  <table className={styles.detailTable}>
                    <thead>
                      <tr>
                        <th>时间</th>
                        <th>方向</th>
                        <th>数量</th>
                        <th>净盈亏</th>
                      </tr>
                    </thead>
                    <tbody>
                      {selectedGroup.trades.map((trade) => (
                        <tr key={trade.TransactionID}>
                          <td>{formatDateTime(trade.DateTime)}</td>
                          <td>{trade['Buy/Sell']} ({trade['Buy/Sell'] === 'Buy' ? 'Long' : 'Short'})</td>
                          <td>{trade.Quantity}</td>
                          <td
                            className={clsx({
                              [styles.positive]: trade.FifoPnlRealized > 0,
                              [styles.negative]: trade.FifoPnlRealized < 0
                            })}
                          >
                            {formatPnlValue(trade.FifoPnlRealized ?? 0)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : (
              <div className={styles.detailSection}>
                <h3 className={styles.detailTitle}>合并交易列表</h3>
                <div className={styles.tableWrapper}>
                  <table className={styles.detailTable}>
                    <thead>
                      <tr>
                        <th>标的</th>
                        <th>方向</th>
                        <th>合并笔数</th>
                        <th>净盈亏</th>
                        <th>胜率</th>
                        <th>ROI</th>
                        <th />
                      </tr>
                    </thead>
                    <tbody>
                      {selectedDay.groups.map((group) => (
                        <tr key={group.key}>
                          <td>{group.symbol}</td>
                          <td>{group.side}</td>
                          <td>{group.tradeTimes}</td>
                          <td
                            className={clsx({
                              [styles.positive]: group.netPnl > 0,
                              [styles.negative]: group.netPnl < 0
                            })}
                          >
                            {formatPnlValue(group.netPnl)}
                          </td>
                          <td>{formatPercent(group.tradeTimes ? group.winCount / group.tradeTimes : null)}</td>
                          <td>{formatPercent(group.absPnl ? group.netPnl / group.absPnl : null)}</td>
                          <td>
                            <button
                              type="button"
                              className={styles.linkButton}
                              onClick={() => setDetailGroupKey(group.key)}
                            >
                              View Details
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </div>
        ) : (
          <div className={styles.modalEmpty}>暂无交易明细。</div>
        )}
      </Modal>
    </div>
  );
}

export default PnLCalendarPage;
