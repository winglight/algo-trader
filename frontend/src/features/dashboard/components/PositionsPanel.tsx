import PanelCard from './PanelCard';
import styles from './PositionsPanel.module.css';
import { PositionItem } from '../types';

interface PositionsPanelProps {
  positions: PositionItem[];
}

function PositionsPanel({ positions }: PositionsPanelProps) {
  return (
    <PanelCard
      title="持仓一览"
      subtitle="实时头寸及浮动盈亏"
      actions={[{ label: '新建对冲' }, { label: '导出' }]}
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
                <td>{position.symbol}</td>
                <td>
                  <span
                    className={
                      position.direction === 'long'
                        ? styles.directionLong
                        : styles.directionShort
                    }
                  >
                    {position.direction === 'long' ? '多' : '空'}
                  </span>
                </td>
                <td>{position.quantity.toLocaleString()}</td>
                <td>{position.avgPrice.toFixed(2)}</td>
                <td>{position.markPrice.toFixed(2)}</td>
                <td>
                  <span
                    className={
                      position.pnl >= 0 ? styles.pnlPositive : styles.pnlNegative
                    }
                  >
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
