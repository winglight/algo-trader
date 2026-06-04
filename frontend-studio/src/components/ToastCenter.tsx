import { useCallback, useEffect } from 'react';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { removeToast } from '@store/toastSlice';
import styles from './ToastCenter.module.css';

interface ToastCenterProps {
  position?: 'top-right';
}

interface ToastMessageProps {
  id: string;
  title?: string;
  message: string;
  variant: 'success' | 'error' | 'info' | 'warning';
  duration?: number;
  onDismiss: (id: string) => void;
}

const ToastMessage = ({ id, title, message, variant, duration, onDismiss }: ToastMessageProps) => {
  useEffect(() => {
    const timer = window.setTimeout(() => onDismiss(id), duration ?? 3000);
    return () => window.clearTimeout(timer);
  }, [duration, id, onDismiss]);

  return (
    <div className={`${styles.toast} ${styles[variant]}`}>
      <div className={styles.content}>
        {title ? <div className={styles.title}>{title}</div> : null}
        <div className={styles.message}>{message}</div>
      </div>
      <button type="button" className={styles.close} onClick={() => onDismiss(id)} aria-label="Dismiss notification">
        x
      </button>
    </div>
  );
};

const ToastCenter = ({ position = 'top-right' }: ToastCenterProps) => {
  const dispatch = useAppDispatch();
  const toasts = useAppSelector((state) => state.toast.items);
  const handleDismiss = useCallback((id: string) => {
    dispatch(removeToast(id));
  }, [dispatch]);

  if (!toasts.length) {
    return null;
  }

  return (
    <div className={`${styles.toastContainer} ${styles[position]}`}>
      {toasts.map((toast) => (
        <ToastMessage
          key={toast.id}
          id={toast.id}
          title={toast.title}
          message={toast.message}
          variant={toast.variant}
          duration={toast.duration}
          onDismiss={handleDismiss}
        />
      ))}
    </div>
  );
};

export default ToastCenter;
