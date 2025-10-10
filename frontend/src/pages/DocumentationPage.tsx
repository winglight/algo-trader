import PageHeader from './components/PageHeader';
import PlaceholderCard from './components/PlaceholderCard';
import styles from './PageLayout.module.css';

function DocumentationPage() {
  return (
    <div className={styles.page}>
      <PageHeader
        title="文档概览"
        description="汇总需求、设计与开发指南的参考入口。"
        actions={[
          { label: '打开设计基线', variant: 'primary' },
          { label: '查看需求文档', variant: 'outline' }
        ]}
      />
      <div className={styles.gridSingleColumn}>
        <PlaceholderCard
          title="核心文档链接"
          description="列出项目内的关键文档路径及下一步的阅读建议。"
        />
      </div>
    </div>
  );
}

export default DocumentationPage;
