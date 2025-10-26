import { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import styles from './Breadcrumbs.module.css';

export interface BreadcrumbItem {
  label: string;
  href?: string;
}

interface BreadcrumbsProps {
  items: BreadcrumbItem[];
  actionSlot?: ReactNode;
}

function Breadcrumbs({ items, actionSlot }: BreadcrumbsProps) {
  return (
    <div className={styles.container}>
      {items.map((item, index) => (
        <span key={item.label} className={styles.item}>
          {item.href ? <Link to={item.href}>{item.label}</Link> : item.label}
          {index < items.length - 1 ? (
            <span className={styles.separator} aria-hidden="true">
              /
            </span>
          ) : null}
        </span>
      ))}
      {actionSlot}
    </div>
  );
}

export default Breadcrumbs;
