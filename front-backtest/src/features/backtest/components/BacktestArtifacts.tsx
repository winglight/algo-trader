import styles from './BacktestDashboard.module.css';
import type { BacktestArtifactDescriptor } from '../types';

export interface BacktestExportState {
  enabled: boolean;
  message?: string;
}

export interface BacktestArtifactsProps {
  artifacts: BacktestArtifactDescriptor[];
  onDownload: (artifact: BacktestArtifactDescriptor) => void;
  onExportChart?: () => void;
  onExportCsv?: () => void;
  exportState?: {
    chart?: BacktestExportState;
    csv?: BacktestExportState;
  };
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

export function BacktestArtifacts({
  artifacts,
  onDownload,
  onExportChart,
  onExportCsv,
  exportState
}: BacktestArtifactsProps) {
  const chartExport = exportState?.chart ?? { enabled: Boolean(onExportChart) };
  const csvExport = exportState?.csv ?? { enabled: Boolean(onExportCsv) };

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
      {(onExportChart || onExportCsv) && (
        <div className={styles.exportSection}>
          <h4>即时导出</h4>
          <div className={styles.exportButtons}>
            {onExportChart ? (
              <button
                type="button"
                onClick={onExportChart}
                disabled={!chartExport.enabled}
              >
                导出图表
              </button>
            ) : null}
            {onExportCsv ? (
              <button type="button" onClick={onExportCsv} disabled={!csvExport.enabled}>
                导出 CSV
              </button>
            ) : null}
          </div>
          {(!chartExport.enabled && chartExport.message) || (!csvExport.enabled && csvExport.message) ? (
            <p className={styles.exportHint}>
              {[chartExport, csvExport]
                .filter((item) => !item.enabled && item.message)
                .map((item) => item.message)
                .join('；')}
            </p>
          ) : null}
        </div>
      )}
    </div>
  );
}

export default BacktestArtifacts;