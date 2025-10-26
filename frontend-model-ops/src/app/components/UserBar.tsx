import { useAppSelector } from '../../store/hooks';
import styles from './UserBar.module.css';

function initials(name: string) {
  return name
    .split(' ')
    .map((segment) => segment[0]?.toUpperCase() ?? '')
    .join('')
    .slice(0, 2);
}

function UserBar() {
  const session = useAppSelector((state) => state.auth.session);

  if (!session) {
    return <div className={styles.container}>Guest</div>;
  }

  return (
    <div className={styles.container}>
      <div className={styles.avatar}>{initials(session.displayName)}</div>
      <div className={styles.meta}>
        <span className={styles.name}>{session.displayName}</span>
        <span className={styles.role}>{session.role}</span>
      </div>
    </div>
  );
}

export default UserBar;
