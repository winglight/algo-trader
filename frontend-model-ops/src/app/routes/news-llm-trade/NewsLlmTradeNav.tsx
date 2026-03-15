import { NavLink } from 'react-router-dom';
import clsx from 'clsx';
import styles from './NewsLlmTrade.module.css';

const navItems = [
  { label: '配置与测试', to: '/news-llm-trade/config' },
  { label: '新闻', to: '/news-llm-trade/news' },
  { label: '运行管理', to: '/news-llm-trade/logs' }
];

function NewsLlmTradeNav() {
  return (
    <nav className={styles.navBar}>
      {navItems.map((item) => (
        <NavLink
          key={item.to}
          to={item.to}
          className={({ isActive }) => clsx(styles.navLink, isActive && styles.navLinkActive)}
        >
          {item.label}
        </NavLink>
      ))}
    </nav>
  );
}

export default NewsLlmTradeNav;
