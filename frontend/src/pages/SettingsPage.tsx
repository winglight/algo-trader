import PageHeader from './components/PageHeader';
import PlaceholderCard from './components/PlaceholderCard';
import styles from './PageLayout.module.css';

function SettingsPage() {
  return (
    <div className={styles.page}>
      <PageHeader
        title="系统配置"
        description="配置主程序参数、通知渠道、权限策略等。"
        actions={[{ label: '保存配置', variant: 'primary' }]}
      />
      <div className={styles.gridTwoColumn}>
        <PlaceholderCard
          title="主程序设置"
          description="包括 API 连接、WebSocket 地址、数据刷新频率等参数。"
        />
        <PlaceholderCard
          title="通知与安全"
          description="管理通知渠道、管理员账号以及访问控制策略。"
        />
      </div>
    </div>
  );
}

export default SettingsPage;
