import PageHeader from './components/PageHeader';
import PlaceholderCard from './components/PlaceholderCard';
import styles from './PageLayout.module.css';

function StrategiesPage() {
  return (
    <div className={styles.page}>
      <PageHeader
        title="策略中心"
        description="配置、启停与监控自动化交易策略的运行状态。"
        actions={[
          { label: '新增策略', variant: 'primary' },
          { label: '导入模板', variant: 'outline' }
        ]}
      />
      <div className={styles.gridTwoColumn}>
        <PlaceholderCard
          title="策略列表"
          description="展示策略运行状态、绑定标的、绩效指标等摘要。"
        />
        <PlaceholderCard
          title="策略详情面板"
          description="用于显示所选策略的持仓、信号、运行日志与可调参数。"
        />
      </div>
    </div>
  );
}

export default StrategiesPage;
