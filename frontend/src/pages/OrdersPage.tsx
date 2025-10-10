import PageHeader from './components/PageHeader';
import PlaceholderCard from './components/PlaceholderCard';
import styles from './PageLayout.module.css';

function OrdersPage() {
  return (
    <div className={styles.page}>
      <PageHeader
        title="订单管理"
        description="查看并操作委托、成交以及批量撤单等功能。"
        actions={[
          { label: '新建订单', variant: 'primary' },
          { label: '导出记录', variant: 'outline' }
        ]}
      />
      <div className={styles.gridSingleColumn}>
        <PlaceholderCard
          title="订单数据表"
          description="分页展示历史订单，支持状态筛选、来源过滤与批量操作。"
        />
      </div>
    </div>
  );
}

export default OrdersPage;
