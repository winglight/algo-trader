import PanelCard, { PanelAction } from './PanelCard';
import styles from './PositionsPanel.module.css';
import { PositionItem } from '../types';
import { formatPriceWithTick } from '../utils/priceFormatting';

interface PositionsPanelProps {
  positions: PositionItem[];
  onSelectSymbol: (symbol: string) => void;
  onConfigureRiskRule: (position: PositionItem) => void;
  onRefresh?: () => void;
}

function PositionsPanel({ positions, onSelectSymbol, onConfigureRiskRule, onRefresh }: PositionsPanelProps) {
  const actions: PanelAction[] = [onRefresh ? { label: '刷新', onClick: onRefresh } : null].filter(Boolean) as PanelAction[];

  return (
    <PanelCard title="持仓信息" actions={actions} className={styles.card}>
      <div className={styles.tableScroller}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>合约</th>
              <th>方向</th>
              <th>数量</th>
              <th>均价</th>
              <th>最新价</th>
              <th>浮动盈亏</th>
              <th>风控</th>
            </tr>
          </thead>
          <tbody>
            {positions.map((position) => (
              <tr key={position.id}>
                <td>
                  <button
                    type="button"
                    className={styles.symbolButton}
                    onClick={() => onSelectSymbol(position.symbol)}
                  >
                    {position.symbol}
                  </button>
                </td>
                <td>
                  <span className={position.direction === 'long' ? styles.directionLong : styles.directionShort}>
                    {position.direction === 'long' ? '多' : '空'}
                  </span>
                </td>
                <td>{position.quantity.toLocaleString()}</td>
                <td>{formatPriceWithTick(position.avgPrice, position.symbol)}</td>
                <td>{formatPriceWithTick(position.markPrice, position.symbol)}</td>
                <td>
                  <span className={position.pnl >= 0 ? styles.pnlPositive : styles.pnlNegative}>
                    {position.pnl.toFixed(2)}
                  </span>
                </td>
                <td>
                  <button
                    type="button"
                    className={styles.riskButton}
                    onClick={() => onConfigureRiskRule(position)}
                  >
                    设置风控
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </PanelCard>
  );
}

export default PositionsPanel;
