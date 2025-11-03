import BacktestForm from '../components/BacktestForm';
import { useBacktestLayoutContext } from './BacktestLayout';

export function BacktestNewRunPage() {
  const { runsStatus, actions } = useBacktestLayoutContext();

  return (
    <div style={{ display: 'grid', gap: 16 }} data-testid="backtest-new-run-page">
      <section>
        <h2>创建新的回测任务</h2>
        <p>填写策略、时间范围等参数，系统会立即提交至回测服务执行。</p>
      </section>
      <BacktestForm onSubmit={actions.submit} disabled={runsStatus === 'loading'} />
    </div>
  );
}

export default BacktestNewRunPage;
