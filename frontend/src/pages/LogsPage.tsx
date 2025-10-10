import PageHeader from './components/PageHeader';
import PlaceholderCard from './components/PlaceholderCard';
import styles from './PageLayout.module.css';

function LogsPage() {
  return (
    <div className={styles.page}>
      <PageHeader
        title="日志与监控"
        description="查询系统运行日志、统计分析与请求追踪。"
        actions={[
          { label: '实时监听', variant: 'primary' },
          { label: '下载日志', variant: 'outline' }
        ]}
      />
      <div className={styles.gridTwoColumn}>
        <PlaceholderCard
          title="日志筛选"
          description="筛选模块、级别、时间范围并展示结果列表。"
        />
        <PlaceholderCard
          title="告警统计"
          description="按模块和级别统计一段时间内的告警次数。"
        />
      </div>
    </div>
  );
}

export default LogsPage;
