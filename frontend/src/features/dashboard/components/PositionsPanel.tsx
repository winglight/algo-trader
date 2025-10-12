import PanelCard from './PanelCard';
import styles from './PositionsPanel.module.css';
import { PositionItem } from '../types';

interface PositionsPanelProps {
  positions: PositionItem[];
  onSelectSymbol: (symbol: string) => void;
  onRefresh?: () => void;
}

function PositionsPanel({ positions, onSelectSymbol, onRefresh }: PositionsPanelProps) {
  return (
    <PanelCard
      title="持仓信息"
      subtitle="当前持仓方向、数量与浮动盈亏"
      actions={[onRefresh ? { label: '刷新', onClick: onRefresh } : null].filter(Boolean) as { label: string; onClick?: () => void }[]}
    >
      <div className={styles.tableWrapper}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>合约</th>
              <th>方向</th>
              <th>数量</th>
              <th>均价</th>
              <th>最新价</th>
              <th>浮动盈亏</th>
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
                <td>{position.avgPrice.toFixed(2)}</td>
                <td>{position.markPrice.toFixed(2)}</td>
                <td>
                  <span className={position.pnl >= 0 ? styles.pnlPositive : styles.pnlNegative}>
                    {position.pnl.toFixed(2)}
                  </span>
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
