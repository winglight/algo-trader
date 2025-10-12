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
import RiskRuleEditorModal from '@components/modals/RiskRuleEditorModal';
import type { RiskRuleItem } from '@features/dashboard/types';
import { saveRiskRule, type SaveRiskRuleArgs } from '@store/thunks/riskRules';
import { resetRiskRuleSave } from '@store/slices/riskSlice';

function RiskRulesPage() {
  const dispatch = useAppDispatch();
  const store = useStore<RootState>();
  const token = useAppSelector((state) => state.auth.token);
  const rules = useAppSelector((state) => state.risk.rules);
  const riskState = useAppSelector((state) => state.risk);
  const metrics = riskState.metrics;
  const events = riskState.events;
  const status = riskState.status;
  const error = riskState.error;
  const fallbackMode = riskState.fallbackMode;

  const realtimeRef = useRef<RiskRealtimeClient | null>(null);
  const [inspectedRule, setInspectedRule] = useState<RiskRuleItem | null>(null);
  const [editorOpen, setEditorOpen] = useState(false);
  const [editingRule, setEditingRule] = useState<RiskRuleItem | null>(null);

  useEffect(() => {
    if (!token || status !== 'idle') {
      return;
    }
    void dispatch(loadRiskOverview());
  }, [dispatch, status, token]);

  useEffect(() => {
    if (!editorOpen) {
      return;
    }
    if (riskState.saveStatus === 'succeeded') {
      setEditorOpen(false);
      setEditingRule(null);
      dispatch(resetRiskRuleSave());
    }
  }, [dispatch, editorOpen, riskState.saveStatus]);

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

  const handleCreateRule = () => {
    dispatch(resetRiskRuleSave());
    setEditingRule(null);
    setEditorOpen(true);
  };

  const handleEditRule = (rule: RiskRuleItem) => {
    dispatch(resetRiskRuleSave());
    setEditingRule(rule);
    setEditorOpen(true);
  };

  const handleCloseEditor = () => {
    setEditorOpen(false);
    setEditingRule(null);
    dispatch(resetRiskRuleSave());
  };

  const handleSubmitRule = (payload: SaveRiskRuleArgs) => {
    void dispatch(saveRiskRule(payload));
  };

  return (
    <div className={styles.page}>
      <PageHeader
        title="风险规则"
        description="维护各标的的止损止盈与仓位控制策略。"
        actions={[
          { label: '新增规则', variant: 'primary', onClick: handleCreateRule },
          { label: '批量导入', variant: 'outline' }
        ]}
      />
      <div className={styles.gridTwoColumn}>
        <div className={styles.column}>
          <RiskMetricsPanel metrics={metrics} fallbackMode={fallbackMode} />
          <RiskRulesPanel
            rules={rules}
            onViewRule={setInspectedRule}
            onCreateRule={handleCreateRule}
            onEditRule={handleEditRule}
          />
        </div>
        <div className={styles.column}>
          <RiskEventsPanel events={events} />
        </div>
      </div>
      <RiskRuleDetailModal open={Boolean(inspectedRule)} rule={inspectedRule} onClose={() => setInspectedRule(null)} />
      <RiskRuleEditorModal
        open={editorOpen}
        rule={editingRule}
        submitting={riskState.saveStatus === 'loading'}
        error={riskState.saveError ?? null}
        onSubmit={handleSubmitRule}
        onClose={handleCloseEditor}
      />
    </div>
  );
}

export default RiskRulesPage;
