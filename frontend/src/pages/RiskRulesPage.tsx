import PageHeader from './components/PageHeader';
import PlaceholderCard from './components/PlaceholderCard';
import styles from './PageLayout.module.css';

function RiskRulesPage() {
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
      <div className={styles.gridSingleColumn}>
        <PlaceholderCard
          title="风险规则列表"
          description="按标的与类型分类显示，支持启用/停用、编辑、删除操作。"
        />
      </div>
    </div>
  );
}

export default RiskRulesPage;
