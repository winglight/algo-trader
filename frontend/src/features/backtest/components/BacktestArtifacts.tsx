import styles from './BacktestDashboard.module.css';
import type { BacktestArtifactDescriptor } from '../types';

export interface BacktestArtifactsProps {
  artifacts: BacktestArtifactDescriptor[];
  onDownload: (artifact: BacktestArtifactDescriptor) => void;
}

const formatSize = (value: number | null | undefined): string => {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    return '未知大小';
  }
  if (value < 1024) {
    return `${value.toFixed(0)} B`;
  }
  if (value < 1024 * 1024) {
    return `${(value / 1024).toFixed(1)} KB`;
  }
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
};

export function BacktestArtifacts({ artifacts, onDownload }: BacktestArtifactsProps) {
  return (
    <div className={styles.artifactsPanel} data-testid="backtest-artifacts">
      <h3>导出文件</h3>
      {artifacts.length ? (
        <ul>
          {artifacts.map((artifact) => (
            <li key={artifact.id}>
              <div>
                <strong>{artifact.name}</strong>
                <br />
                <small>
                  {artifact.type} · {formatSize(artifact.size)} ·{' '}
                  {new Date(artifact.createdAt).toLocaleString('zh-CN')}
                </small>
              </div>
              <button type="button" onClick={() => onDownload(artifact)}>
                下载
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <p>暂无导出文件。</p>
      )}
    </div>
  );
}

export default BacktestArtifacts;
