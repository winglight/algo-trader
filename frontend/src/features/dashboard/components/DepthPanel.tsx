import PanelCard from './PanelCard';
import styles from './DepthPanel.module.css';
import { DepthSnapshot } from '../types';

interface DepthPanelProps {
  depth: DepthSnapshot;
}

function DepthPanel({ depth }: DepthPanelProps) {
  return (
    <PanelCard
      title="盘口深度"
      subtitle="TOP3 买卖盘"
      actions={[{ label: '订阅 DOM' }]}
    >
      <div className={styles.container}>
        <div className={styles.tableWrapper}>
          <div className={styles.title}>买盘</div>
          <table className={styles.table}>
            <thead>
              <tr>
                <th>价格</th>
                <th>数量</th>
              </tr>
            </thead>
            <tbody>
              {depth.bids.map((bid, index) => (
                <tr key={`bid-${index}`}>
                  <td className={styles.bid}>{bid.price.toFixed(2)}</td>
                  <td>{bid.size.toLocaleString()}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className={styles.tableWrapper}>
          <div className={styles.title}>卖盘</div>
          <table className={styles.table}>
            <thead>
              <tr>
                <th>价格</th>
                <th>数量</th>
              </tr>
            </thead>
            <tbody>
              {depth.asks.map((ask, index) => (
                <tr key={`ask-${index}`}>
                  <td className={styles.ask}>{ask.price.toFixed(2)}</td>
                  <td>{ask.size.toLocaleString()}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </PanelCard>
  );
}

export default DepthPanel;
