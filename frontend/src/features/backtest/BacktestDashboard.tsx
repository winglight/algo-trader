import { useEffect } from 'react';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { loadBacktestRuns } from '@store/thunks/backtest';
import { selectBacktestRuns } from '@store/slices/backtestSlice';

function BacktestDashboard() {
  const dispatch = useAppDispatch();
  const runs = useAppSelector(selectBacktestRuns);
  const runsStatus = useAppSelector((state) => state.backtest.runsStatus);
  const selectedRunId = useAppSelector((state) => state.backtest.selectedRunId);

  useEffect(() => {
    if (runsStatus === 'idle') {
      dispatch(loadBacktestRuns());
    }
  }, [dispatch, runsStatus]);

  return (
    <div style={{ padding: 16 }}>
      <h1 style={{ marginBottom: 12 }}>回测控制台</h1>
      {runsStatus === 'loading' && <div>加载中…</div>}
      {runsStatus === 'failed' && <div>加载失败，请检查后端服务或令牌</div>}
      {!runs.length && runsStatus === 'succeeded' && <div>暂无回测记录</div>}
      {runs.length > 0 && (
        <div>
          <div style={{ marginBottom: 8 }}>当前选择的回测：{selectedRunId ?? '未选择'}</div>
          <table style={{ width: '100%', borderCollapse: 'collapse' }}>
            <thead>
              <tr>
                <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>名称</th>
                <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>策略</th>
                <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>标的</th>
                <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>周期</th>
                <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>状态</th>
                <th style={{ textAlign: 'left', borderBottom: '1px solid #ddd', padding: 8 }}>更新时间</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((run) => (
                <tr key={run.id} style={{ background: run.id === selectedRunId ? '#f6f8fa' : undefined }}>
                  <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{run.name}</td>
                  <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{run.strategyId}</td>
                  <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{run.symbol}</td>
                  <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{run.timeframe}</td>
                  <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{run.status}</td>
                  <td style={{ borderBottom: '1px solid #eee', padding: 8 }}>{run.updatedAt}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export default BacktestDashboard;