import styles from './LoadingIndicator.module.css';

interface LoadingIndicatorProps {
  message?: string;
}

function LoadingIndicator({ message = '加载中...' }: LoadingIndicatorProps) {
  return (
    <div className={styles.wrapper} role="status" aria-live="polite">
      <div className={styles.spinner} />
      <span className={styles.message}>{message}</span>
    </div>
  );
}

export default LoadingIndicator;
