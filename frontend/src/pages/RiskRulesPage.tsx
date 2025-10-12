import { useEffect, useRef, useState } from 'react';
import { useStore } from 'react-redux';
import PageHeader from './components/PageHeader';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import RouteError from '@components/layout/RouteError';
import styles from './PageLayout.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { loadRiskOverview } from '@store/thunks/loadRiskOverview';
import RiskRulesPanel from '@features/dashboard/components/RiskRulesPanel';
import RiskMetricsPanel from '@features/risk/components/RiskMetricsPanel';
import RiskEventsPanel from '@features/risk/components/RiskEventsPanel';
import type { RootState } from '@store/index';
import { RiskRealtimeClient } from '@services/riskRealtime';
import RiskRuleDetailModal from '@components/modals/RiskRuleDetailModal';
import type { RiskRuleItem } from '@features/dashboard/types';

function RiskRulesPage() {
  const dispatch = useAppDispatch();
  const store = useStore<RootState>();
  const token = useAppSelector((state) => state.auth.token);
  const rules = useAppSelector((state) => state.risk.rules);
  const metrics = useAppSelector((state) => state.risk.metrics);
  const events = useAppSelector((state) => state.risk.events);
  const status = useAppSelector((state) => state.risk.status);
  const error = useAppSelector((state) => state.risk.error);
  const fallbackMode = useAppSelector((state) => state.risk.fallbackMode);

  const realtimeRef = useRef<RiskRealtimeClient | null>(null);
  const [inspectedRule, setInspectedRule] = useState<RiskRuleItem | null>(null);

  useEffect(() => {
    if (!token || status !== 'idle') {
      return;
    }
    void dispatch(loadRiskOverview());
  }, [dispatch, status, token]);

  useEffect(() => {
    if (!token) {
      return;
    }
    const client = new RiskRealtimeClient({
      dispatch,
      tokenProvider: () => store.getState().auth.token
    });
    realtimeRef.current = client;
    void client.connect();
    return () => {
      realtimeRef.current = null;
      void client.disconnect();
    };
  }, [dispatch, store, token]);

  if (status === 'loading' && rules.length === 0) {
    return <LoadingIndicator message="正在加载风控规则与指标..." />;
  }

  if (status === 'failed' && error) {
    return <RouteError status={500} message={error} />;
  }

  return (
    <div className={styles.page}>
      <PageHeader
        title="风险规则"
        description="维护各标的的止损止盈与仓位控制策略。"
        actions={[
          { label: '新增规则', variant: 'primary' },
          { label: '批量导入', variant: 'outline' }
        ]}
      />
      <div className={styles.gridTwoColumn}>
        <div className={styles.column}>
          <RiskMetricsPanel metrics={metrics} fallbackMode={fallbackMode} />
          <RiskRulesPanel rules={rules} onViewRule={setInspectedRule} />
        </div>
        <div className={styles.column}>
          <RiskEventsPanel events={events} />
        </div>
      </div>
      <RiskRuleDetailModal open={Boolean(inspectedRule)} rule={inspectedRule} onClose={() => setInspectedRule(null)} />
    </div>
  );
}

export default RiskRulesPage;
