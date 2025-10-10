import { useRouteError } from 'react-router-dom';
import styles from './RouteError.module.css';

interface RouteErrorProps {
  status?: number;
  message?: string;
}

function RouteError({ status, message }: RouteErrorProps) {
  const error = useRouteError() as { status?: number; statusText?: string; message?: string } | undefined;
  const effectiveStatus = status ?? error?.status ?? 500;
  const effectiveMessage =
    message ?? error?.statusText ?? error?.message ?? '页面加载失败，请稍后再试。';

  return (
    <div className={styles.wrapper}>
      <div className={styles.badge}>{effectiveStatus}</div>
      <div>
        <h2 className={styles.title}>无法加载页面</h2>
        <p className={styles.message}>{effectiveMessage}</p>
      </div>
    </div>
  );
}

export default RouteError;
